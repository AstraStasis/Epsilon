"""Conversation understanding: offers, assent, statements, live-situation answers, noise. Scripted model."""
import json
import multiprocessing as mp
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from epsilon import desktop, understanding
from epsilon.brain import Brain, MEMORY_NOTE
from epsilon.core import Settings, is_sleep
from epsilon.group import Room
from epsilon.storage import Reminders

SNAP = {"now": "Thursday 3 December 2026, 9:18 AM", "foreground": "Opera - Google Search",
        "open_apps": ["Opera", "Spotify (minimized)"], "playing": "Caramel Pain by Hoshimachi Suisei (Spotify, paused)"}


def meaning(request, route, act="request", clear=True):
    return iter([json.dumps({"request": request, "act": act, "route": route, "clear": clear})])


class Speech:
    def __init__(self):
        self.lines, self.said = [], ""
    def bind(self, turn): pass
    def heard(self, turn): return self.said
    def enqueue_sentence(self, text, turn=None): self.lines.append(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        b = self.brain = Brain.__new__(Brain)
        b.config, b.model = Settings(), "test"
        b.epoch, b.turn, b.history, b.last_turn = mp.get_context("spawn").Value("i", 1), 1, [], None
        b.pending_confirmation, b.history_path = None, Path(self.tmp.name) / "c.json"
        b.reminders, b.room, b.tts, b.memory = Reminders(Path(self.tmp.name) / "r.json"), Room(), Speech(), None
        b.events = []
        b.emit = lambda *a: b.events.append(a)
        b._turn_snapshot = lambda: dict(SNAP)
        b._start_prefetch = lambda text, turn: None
        b._personal_facts = lambda: []
        b._learn_from = lambda text: None

    def tearDown(self):
        self.tmp.cleanup()

    def epsilon_says(self, text):
        """Simulates a reply that was actually heard, then the next user turn begins."""
        self.brain.history.append({"role": "assistant", "content": "(placeholder)"})
        self.brain.history.pop()
        self.brain.tts.said = text
        self.brain.last_turn = 0
        self.brain.commit_heard()
        self.brain.tts.said = ""


class UnderstandingHelpers(unittest.TestCase):
    def test_noise_and_offers(self):
        for noise in ("D", "um", "By the way", "okay well", ""):
            self.assertTrue(understanding.is_noise(noise), noise)
        for real in ("no", "go", "Open Spotify", "What day is it?"):
            self.assertFalse(understanding.is_noise(real), real)
        self.assertEqual(understanding.offer_from(
            "I only have the search results open. Shall I open the first result and read it?"),
            "open the first result and read it")
        self.assertEqual(understanding.offer_from("Would you like me to look at your screen?"), "look at my screen")
        self.assertEqual(understanding.offer_from("It is 9 AM."), "")

    def test_parse_validates_and_defaults(self):
        self.assertIsNone(understanding.parse("not json", "x"))
        self.assertIsNone(understanding.parse('{"route": "launch_missiles"}', "x"))
        self.assertEqual(understanding.parse('{"route": "chat"}', "hello")["request"], "hello")

    def test_prompt_carries_context(self):
        history = [{"role": "assistant", "content": "Spotify is already open."},
                   {"role": "user", "content": "No, it's minimized, pull it up"}]
        msgs = understanding.messages("No, it's minimized, pull it up", history, SNAP, "Spotify is already open.")
        payload = json.loads(msgs[-1]["content"])
        self.assertEqual(payload["epsilon_said"], "Spotify is already open.")
        self.assertIn("Spotify (minimized)", payload["situation"]["open_apps"])


class OfferTests(Base):
    def test_yes_runs_exactly_what_was_offered(self):
        b = self.brain
        self.epsilon_says("I only have the search results open. Shall I open the first result and read it?")
        with patch.object(b, "_llm_try_dispatch_tool", return_value="Opened the article.") as planner, \
                patch.object(b, "_tokens") as model:
            b.process("Yes, go ahead.", 1)
        planner.assert_called_once()
        self.assertEqual(planner.call_args.args[0], "open the first result and read it")
        self.assertFalse([c for c in model.call_args_list if c.kwargs.get("format")])  # no extra understanding call

    def test_no_declines_the_offer_without_acting(self):
        b = self.brain
        self.epsilon_says("Shall I take a look at the screen?")
        with patch.object(b, "_llm_try_dispatch_tool") as planner, patch.object(b, "_tokens") as model:
            b.process("No thanks", 1)
        planner.assert_not_called()
        model.assert_not_called()
        self.assertEqual(b.tts.lines, ["Alright."])

    def test_yes_with_nothing_offered_is_never_a_web_search(self):
        b = self.brain
        streams = [meaning("Yes, go ahead.", "chat", "assent"), iter(["What would you like me to do?"])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)) as model, \
                patch.object(b, "_answer_facts") as facts, patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("Yes, go ahead.", 1)
        facts.assert_not_called()
        planner.assert_not_called()
        self.assertIn("nothing was pending", model.call_args_list[1].args[0][0]["content"])


class RouteTests(Base):
    def test_day_question_is_answered_from_the_live_situation(self):
        b = self.brain
        streams = [meaning("Is it a weekday today?", "state", "question"), iter(["It's Thursday, the 3rd of December."])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)), \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("Is it a weekday today?", 1)
        planner.assert_not_called()
        self.assertEqual(b.tts.lines, ["It's Thursday, the 3rd of December."])

    def test_state_answer_cannot_invent_beyond_the_snapshot(self):
        b = self.brain
        streams = [meaning("What day is it today?", "state", "question"), iter(["It's Friday, sir."])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)):
            b.process("what day is it right now honestly", 1)
        self.assertEqual(b.tts.lines, ["I can't tell that from here.", "Shall I take a look at the screen?"])

    def test_resolved_request_reaches_the_planner_with_original_words(self):
        b = self.brain
        b.history.append({"role": "assistant", "content": "Spotify is already open."})
        with patch.object(b, "_tokens", return_value=meaning(
                "Bring the minimized Spotify window to the front.", "tool", "correction")), \
                patch.object(b, "_llm_try_dispatch_tool", return_value="Switched to Spotify.") as planner:
            b.process("No, it's currently minimized right now, could you pull it up?", 1)
        self.assertEqual(planner.call_args.args, ("Bring the minimized Spotify window to the front.",
                                                  "No, it's currently minimized right now, could you pull it up?"))

    def test_statement_is_answered_not_executed(self):
        b = self.brain
        streams = [meaning("The article is behind a paywall.", "chat", "statement"),
                   iter(["Ah, a paywall. Shall I look for the same story elsewhere?"])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)) as model, \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("Oh, it looks like we are in a paywall and we can't read the whole article.", 1)
        planner.assert_not_called()
        self.assertIn("not asking for a new action", model.call_args_list[1].args[0][0]["content"])

    def test_ignore_and_unclear(self):
        b = self.brain
        with patch.object(b, "_tokens", return_value=meaning("", "ignore", "fragment", False)):
            b.process("and they use", 1)
        self.assertEqual(b.tts.lines, [])
        # A real sentence is never dropped silently: at worst it gets a conversational reply.
        streams = [meaning("", "ignore", "fragment", False), iter(["Sorry, what do they use it for?"])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)):
            b.process("and what they use it.", 1)
        self.assertEqual(len(b.tts.lines), 1)  # e.g. "Sorry, I didn't catch that." - spoken, never silent
        b.tts.lines.clear()
        with patch.object(b, "_tokens", return_value=meaning("Blorp the thing", "tool", "request", False)), \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("could we maybe blorp the thing over", 1)
        planner.assert_not_called()
        self.assertEqual(b.tts.lines, ["Sorry, I didn't catch that."])
        b.tts.lines.clear()
        with patch.object(b, "_tokens") as model:
            b.process("D", 1)
        model.assert_not_called()
        self.assertEqual(b.tts.lines, [])

    def test_memory_questions_answer_from_memory(self):
        b = self.brain
        streams = [meaning("Summarize what we talked about earlier.", "memory", "request"), iter(["We talked about Ado."])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)) as model:
            b.process("How could you summarize what we've talked about from earlier?", 1)
        self.assertIn(MEMORY_NOTE.strip()[:40], model.call_args_list[1].args[0][0]["content"])


class SmallerFixes(Base):
    def test_now_playing_is_read_from_the_media_session(self):
        b = self.brain
        with patch.object(desktop, "describe_now_playing", return_value="That's Caramel Pain by Hoshimachi Suisei on Spotify.") as now, \
                patch.object(b, "_tokens") as model:
            b.process("Could you identify what music is playing right now?", 1)
        now.assert_called_once()
        model.assert_not_called()

    def test_action_summary_drops_invented_details(self):
        b = self.brain
        b.agent = Mock(state={}, last_results=[
            {"tool": "open_application", "ok": True, "verified": True, "message": "Opened Spotify."},
            {"tool": "control_media", "ok": True, "verified": False, "message": "Toggled media playback."}])
        with patch.object(b, "_tokens", return_value=iter(["Spotify is now playing a curated playlist with Ado tracks."])):
            b._reply_to_result("Open Spotify and play the music", "Opened Spotify. Toggled media playback.", 1)
        self.assertNotIn("Ado", " ".join(b.tts.lines))
        self.assertEqual(b.tts.lines, ["Opened Spotify.", "Toggled media playback."])

    def test_hide_inside_a_sentence_and_filler_standby(self):
        b = self.brain
        b.process("You can hide yourself for now.", 1)
        self.assertIn(("hidden", 1, True), b.events)
        b.events.clear()
        with patch.object(b, "_tokens", return_value=meaning("Why do you hide yourself?", "chat", "question")):
            try:
                b.process("why do you hide yourself", 1)
            except StopIteration:
                pass
        self.assertNotIn(("hidden", 1, True), b.events)
        self.assertTrue(is_sleep("Okay, um, stand by"))

    def test_misheard_app_names_resolve_to_open_apps(self):
        with patch.object(desktop, "_open_app_names", return_value={"opera", "spotify", "discord"}):
            self.assertEqual(desktop.resolve_app_name("OpenRGX"), "opera gx")
            self.assertEqual(desktop.resolve_app_name("spotifi"), "spotify")
            self.assertEqual(desktop.resolve_app_name("minecraft"), "minecraft")


class DirectInboxTests(Base):
    def test_latest_email_skips_the_planner_and_returns_one(self):
        from epsilon.agent import Result, SemanticAgent
        b = self.brain
        google = Mock()
        google.gmail_inbox.return_value = Result(True, "1 email. 1: from Shopee, Order delivered.", True,
                                                 {"messages": [{"from": "Shopee", "subject": "Order delivered"}]})
        env = Mock(google=Mock(return_value=google))
        b.agent = SemanticAgent(b, env, Path(self.tmp.name) / "ctx.json")
        with patch.object(b, "_tokens", return_value=meaning("Check my email and tell me the latest email.", "tool")), \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("could you check my email and tell me the latest email just one of them", 1)
        planner.assert_not_called()
        self.assertEqual(google.gmail_inbox.call_args.kwargs["max_results"], 1)
        self.assertNotIn("is:unread", google.gmail_inbox.call_args.kwargs["query"])
        self.assertEqual(b.tts.lines, ["Your latest email is from Shopee: Order delivered."])

    def test_specific_email_requests_still_use_the_planner(self):
        b = self.brain
        for text in ("find the email from my landlord", "read the second email", "send an email to bob"):
            with patch.object(b, "_tokens", return_value=meaning(text, "tool")), \
                    patch.object(b, "_llm_try_dispatch_tool", return_value="Done.") as planner:
                b.process(text + " please now", 1)
            planner.assert_called_once()


class SafeguardTests(Base):
    def test_sound_alike_app_names_from_the_logs(self):
        apps = ["Opera GX", "Spotify", "Discord", "VS Code", "Notepad"]
        for heard in ("No, pull up my Oprah Jicks.", "I'll pull up my spoper jacks", "Search something on the OpenRGX"):
            self.assertEqual([app for _, app in understanding.sounds_like(heard, apps)], ["Opera GX"], heard)
        self.assertEqual(understanding.sounds_like("pull up this cord", apps), [("this cord", "Discord")])
        for normal in ("I love this song", "what time is it", "open the operation manual", "open spotify"):
            self.assertEqual(understanding.sounds_like(normal, apps), [], normal)
        payload = json.loads(understanding.messages("No, pull up my Oprah Jicks.", [{"role": "user", "content": "x"}],
                                                    {"open_apps": ["Opera GX (minimized)"]})[-1]["content"])
        self.assertIn("Opera GX", payload["probably_misheard"][0])

    def test_examples_never_use_the_owners_own_entities(self):
        text = json.dumps(understanding.EXAMPLES)
        for private in ("Ado", "Lemon", "Caramel Pain", "Azari", "Oprah", "OpenRGX"):
            self.assertNotIn(private, text)

    def test_chat_cannot_introduce_unchecked_titles(self):
        b = self.brain
        streams = [meaning("Tell me about her.", "chat", "statement"),
                   iter(['She is a singer. ', 'She is popular for "Koi no Uta." ', 'Lovely voice.'])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)):
            b.process("she sounds lovely to me honestly", 1)
        spoken = " ".join(b.tts.lines)
        self.assertNotIn("Koi no Uta", spoken)
        self.assertIn("check the details", spoken)

    def test_world_question_filed_as_chat_is_still_fact_checked(self):
        b = self.brain
        with patch.object(b, "_tokens", return_value=meaning("Name one of Adele's famous songs.", "chat", "question")), \
                patch.object(b, "_answer_facts") as facts:
            b.process("Name one of her famous songs.", 1)
        facts.assert_called_once()
        with patch.object(b, "_tokens", side_effect=[meaning("What can you do?", "chat", "question"), iter(["Plenty."])]), \
                patch.object(b, "_answer_facts") as facts:
            b.process("So what can you actually do for me?", 1)
        facts.assert_not_called()


if __name__ == "__main__":
    unittest.main()
