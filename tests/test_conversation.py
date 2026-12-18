"""Conversation regressions with fake speech and tools; no desktop side effects."""
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest
import test_agent
from test_grounding import Base
from epsilon.brain import clock_request
from epsilon.core import Cancelled


class ConversationTests(Base):
    def attach_agent(self, **state):
        agent = SimpleNamespace(state=state, save=Mock(), context=lambda: state, last_results=[])
        self.brain.agent = agent
        return agent

    def test_complaints_do_not_trigger_actions_by_keyword(self):
        for text in ("You keep opening the wrong browser", "I didn't ask you to delete that",
                     "Why do you say you need to read a document?", "I can't hear you properly"):
            with self.subTest(text=text), patch.object(self.brain, "_classify", return_value="chat") as classify:
                self.assertEqual(self.brain._route(text), "chat")

    def test_pending_task_does_not_hijack_topic_change(self):
        agent = self.attach_agent(pending_goal="Search", pending_question="Which topic?")
        with patch.object(self.brain, "_classify", return_value="chat"), \
                patch.object(self.brain, "_chat") as chat, patch.object(self.brain, "_learn_from"), \
                patch.object(self.brain, "_run_agent") as run:
            self.brain.process("How are you feeling?", 1)
        chat.assert_called_once()
        run.assert_not_called()
        self.assertNotIn("pending_goal", agent.state)

    def test_short_answer_can_still_complete_pending_task(self):
        self.attach_agent(pending_goal="Search", pending_question="Which topic?")
        with patch.object(self.brain, "_classify", return_value="tool"), \
                patch.object(self.brain, "_run_agent", return_value=True) as run:
            self.brain.process("Solar energy", 1)
        run.assert_called_once_with("Solar energy", 1)

    def test_reports_are_not_inserted_as_spoken_history(self):
        with patch.object(self.brain, "_llm_try_dispatch_tool", return_value="Opened the folder."):
            self.brain._run_agent("Open the folder", 1)
        self.assertEqual(self.brain.history, [])
        self.brain.last_turn = 1
        self.brain.tts.heard = lambda turn: "Opened the folder."
        self.brain.commit_heard()
        self.assertEqual(self.brain.history, [{"role": "assistant", "content": "Opened the folder."}])

    def test_silent_wake_replay_and_configurable_action_ack(self):
        self.brain.process("Wake up.", 1)
        self.assertEqual(self.brain.tts.lines, [])
        self.brain.config.ack_actions = False
        self.brain.on_plan([{"tool": "browser_search"}])
        self.assertEqual(self.brain.tts.lines, [])
        self.brain.config.ack_actions = True
        self.brain.on_plan([{"tool": "browser_search"}])
        self.assertEqual(self.brain.tts.lines, ["On it, sir."])
        self.brain.on_plan([{"tool": "browser_search"}])
        self.assertEqual(self.brain.tts.lines, ["On it, sir."], "never double-ack the same turn")

    def test_compound_clock_and_correction(self):
        for text in ("Could you tell me what time and day is it?", "What time and date is it right now?"):
            self.assertEqual(clock_request(text), ("get_time", "get_date"))
        self.assertEqual(clock_request("What do you mean read the page? Just tell me what day is it right now."), ("get_date",))
        for text in ("What time is my meeting?", "What day was she born?", "Open the date file", "What is time dilation?"):
            self.assertFalse(clock_request(text))

    def test_complex_failure_gets_evidence_based_response(self):
        agent = self.attach_agent()
        agent.last_results = [{"tool": "browser_search", "ok": False, "verified": False,
                               "message": "The browser connection is unavailable."}]
        with patch.object(self.brain, "_tokens", return_value=iter(["I couldn't search because the browser isn't connected."])) as model:
            self.brain._reply_to_result("Search cats", "The browser connection is unavailable.", 1)
        self.assertIn('"ok": false', model.call_args.args[0][0]["content"])
        self.assertEqual(len(self.brain.tts.lines), 1)

    def test_response_failure_falls_back_and_cancellation_stays_silent(self):
        agent = self.attach_agent()
        agent.last_results = [{"tool": "browser_search", "ok": False, "message": "Browser unavailable."}]
        with patch.object(self.brain, "_tokens", side_effect=RuntimeError("offline")):
            self.brain._reply_to_result("Search cats", "Browser unavailable.", 1)
        self.assertEqual(self.brain.tts.lines, ["Browser unavailable."])
        self.brain.tts.lines.clear()
        with patch.object(self.brain, "_tokens", side_effect=Cancelled):
            with self.assertRaises(Cancelled):
                self.brain._reply_to_result("Search cats", "Browser unavailable.", 1)
        self.assertEqual(self.brain.tts.lines, [])

    def test_confirmation_is_not_reworded(self):
        agent = self.attach_agent()
        agent.last_results = [{"ok": False}]
        self.brain.pending_confirmation = object()
        with patch.object(self.brain, "_tokens") as model:
            self.brain._reply_to_result("Send it", "Send this email to Alice? Say confirm.", 1)
        model.assert_not_called()
        self.assertEqual(" ".join(self.brain.tts.lines), "Send this email to Alice? Say confirm.")


class FailureRecoveryTests(unittest.TestCase):
    setUp = test_agent.AgentTests.setUp
    tearDown = test_agent.AgentTests.tearDown
    intent = test_agent.AgentTests.intent
    action = test_agent.AgentTests.action
    def test_assent_does_not_repeat_failed_operation(self):
        self.agent.state["last_results"] = [{"tool": "browser_search", "ok": False, "message": "No browser connection."}]
        with patch.object(self.agent, "_json", side_effect=[self.intent(), self.action()]):
            result = self.agent.run("Go ahead.")
        self.assertEqual(self.env.calls, [])
        self.assertIn("already failed", result)
        self.assertFalse(self.agent.context()["previous_outcomes"][0]["ok"])

    def test_explicit_retry_is_allowed(self):
        self.agent.state["last_results"] = [{"tool": "browser_search", "ok": False}]
        action = dict(self.action(), finish_after_action=True)
        with patch.object(self.agent, "_json", side_effect=[self.intent(), action]):
            self.agent.run("Try searching AI again")
        self.assertEqual(len(self.env.calls), 1)
