import multiprocessing as mp
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from epsilon.agent import SemanticAgent, Result
from epsilon.actions import WindowsEnvironment


class Environment:
    def __init__(self):
        self.calls = []
        self.result = Result(True, "Search verified.", True)
    def begin(self): pass
    def observe(self):
        return {"foreground": {"app": "brave.exe", "title": (self.calls[-1][0]+" - Google Search") if self.calls else "New Tab", "hwnd": 123}}
    def browser_search(self, query: str, browser: str = "current", create_new_tab: bool = False):
        """Search the specified query in the foreground browser."""
        self.calls.append((query, browser, create_new_tab))
        if self.result.ok:
            return Result(True, f"Searched for {query} in {browser}" + (" in a new tab." if create_new_tab else " in the existing tab."), True)
        return self.result
    def tools(self, domains, agent): return {"browser_search": self.browser_search}
    def execute(self, name, fn, args): return fn(**args)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, history=[],
                                     pending_confirmation=None, emit=Mock())
        self.env = Environment()
        self.agent = SemanticAgent(self.brain, self.env, Path(self.tmp.name)/"context.json")
    def tearDown(self): self.tmp.cleanup()
    def intent(self): return {"mode":"action", "domains":["browser"], "goal":"Search AI", "topic":"AI"}
    def action(self): return {"decision":"act", "next_action":{"tool":"browser_search", "args":{"query":"AI", "create_new_tab":True}}}
    def test_action_receives_context_and_only_actual_result_is_reported(self):
        self.agent.state["topic"] = "artificial intelligence"
        with patch.object(self.agent, "_json", side_effect=[self.intent(), self.action(), {"decision":"done", "message":"Invented success"}]) as model:
            answer = self.agent.run("open a new tab and search that")
        self.assertIn("Searched for AI", answer)
        self.assertEqual(self.env.calls, [("AI", "current", True)])
        self.assertEqual(model.call_args_list[0].args[1]["context"]["topic"], "artificial intelligence")
    def test_failure_stops_before_next_action(self):
        self.env.result = Result(False, "Wrong window")
        with patch.object(self.agent, "_json", side_effect=[self.intent(), self.action()]) as model:
            self.assertEqual(self.agent.run("search AI"), "Wrong window")
        self.assertEqual(model.call_count, 2)
    def test_missing_topic_persists_question_without_action(self):
        with patch.object(self.agent, "_json", return_value={"mode":"clarify", "goal":"Search topic", "question":"Which topic?"}):
            self.assertEqual(self.agent.run("search this topic"), "Which topic?")
        self.assertEqual(self.env.calls, [])
        self.assertEqual(self.agent.context()["pending_goal"], "Search topic")
    def test_no_repeated_action(self):
        with patch.object(self.agent, "_json", side_effect=[self.intent(), self.action(), self.action()]):
            self.assertIn("Searched for AI", self.agent.run("search AI"))
        self.assertEqual(len(self.env.calls), 1)

    def test_focus_change_stops_before_input(self):
        env = WindowsEnvironment(self.brain)
        env.hwnd = 123
        with patch("win32gui.IsWindow", return_value=True), patch("epsilon.desktop._get_target_app_window", return_value=456), patch("epsilon.desktop._force_foreground_window") as focus:
            with self.assertRaisesRegex(RuntimeError, "focus changed"):
                env.focus(123)
            focus.assert_not_called()

    def test_create_file_never_overwrites(self):
        env = WindowsEnvironment(self.brain)
        target = Path(self.tmp.name)/"existing.txt"
        target.write_text("keep")
        with self.assertRaises(FileExistsError):
            env.create_text_file(str(target), "replace")
        self.assertEqual(target.read_text(), "keep")
    def test_chat_does_not_use_tools(self):
        with patch.object(self.agent, "_json", return_value={"mode":"chat", "topic":"AI"}):
            self.assertIsNone(self.agent.run("explain AI"))
        self.assertEqual(self.env.calls, [])

    def test_unrelated_tools_cannot_execute_even_when_planner_selects_them(self):
        for request, tool in (("set an alarm at 10 pm", "set_system_volume"),
                              ("retrieve my favorite color", "get_clipboard")):
            called = Mock()
            intent = {"mode": "action", "domains": ["system"], "goal": request, "topic": "",
                      "steps": [{"tool": tool, "instruction": request}]}
            with patch.object(self.env, "tools", return_value={tool: called}), \
                    patch.object(self.agent, "interpret", return_value=intent):
                self.agent.run(request)
            called.assert_not_called()
    def test_document_save_verifies_and_never_overwrites(self):
        env = WindowsEnvironment(self.brain)
        env.agent = self.agent
        self.agent.state["artifact"] = "My exact text.\nSecond paragraph."
        for suffix in (".txt", ".docx"):
            # A file Epsilon did not save is never overwritten.
            foreign = Path(self.tmp.name)/("existing"+suffix)
            foreign.write_bytes(b"keep")
            self.assertFalse(env.save_document(str(foreign)).ok)
            self.assertEqual(foreign.read_bytes(), b"keep")
            # Epsilon's own file: saving again is a revision, and the previous version is kept as .prev.
            target = Path(self.tmp.name)/("sample"+suffix)
            self.assertTrue(env.save_document(str(target)).verified)
            before = target.read_bytes()
            self.agent.state["artifact"] = "Revised text."
            result = env.save_document(str(target))
            self.assertTrue(result.ok and result.message.startswith("Updated"))
            self.assertEqual(target.with_name(target.name + ".prev").read_bytes(), before)
            self.agent.state["artifact"] = "My exact text.\nSecond paragraph."
    def test_unknown_topic_cannot_be_searched_literally(self):
        env = WindowsEnvironment(self.brain)
        self.assertFalse(env.browser_search("this topic").ok)

    def test_time_query_is_an_observed_fact(self):
        env = WindowsEnvironment(self.brain)
        result = env.execute("get_time", lambda: "It is 10:00 PM.", {})
        self.assertTrue(result.ok and result.verified)

    def test_ordered_steps_advance_only_after_execution(self):
        intent = self.intent()
        intent["steps"] = ["Search AI", "Search dogs"]
        first = self.action()
        first["finish_after_action"] = True
        second = self.action()
        second["next_action"]["args"]["query"] = "dogs"
        second["finish_after_action"] = True
        with patch.object(self.agent, "_json", side_effect=[intent, first, second]) as model:
            self.agent.run("search AI and then dogs")
        self.assertEqual([c[0] for c in self.env.calls], ["AI", "dogs"])
        self.assertEqual(model.call_args_list[2].args[1]["current_step"], "Search dogs")

    def test_planned_tool_survives_wrong_domain_hint(self):
        intent = self.intent()
        intent["domains"] = ["apps"]
        intent["steps"] = [{"instruction": "Search AI", "tool": "browser_search"}]
        original = self.env.tools
        self.env.tools = lambda domains, agent: original(domains, agent) if domains == ["browser"] else {}
        action = self.action()
        action["finish_after_action"] = True
        with patch.object(self.agent, "_json", side_effect=[intent, action]):
            self.assertIn("Searched", self.agent.run("search AI"))


if __name__ == "__main__": unittest.main()
