"""Tests for the 2026-11-30 upgrade: speed routing, vision, group mode, clap wake, hide, Google, save/run."""
import multiprocessing as mp
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import numpy as np
from epsilon.agent import SemanticAgent, Result
from epsilon.actions import WindowsEnvironment
from epsilon.brain import Brain, ACTION_HINT, LOOK_RE
from epsilon.clap import ClapDetector
from epsilon.core import Settings, is_hide, is_show
from epsilon.group import Room, parse_command
from epsilon.storage import Reminders
from epsilon import google_apps, vision, desktop

RNG = np.random.default_rng(7)
SR = 16000


def pcm(signal):
    return (np.clip(signal, -1, 1) * 32767).astype(np.int16).tobytes()


def clap(amp=0.5):
    t = np.arange(int(0.12 * SR)) / SR
    return amp * RNG.standard_normal(len(t)) * np.exp(-t / 0.012)


def quiet(seconds):
    return 0.001 * RNG.standard_normal(int(seconds * SR))


def voice(seconds):
    t = np.arange(int(seconds * SR)) / SR
    envelope = np.clip(np.sin(2 * np.pi * 3 * t), 0, 1)
    return 0.3 * envelope * sum(np.sin(2 * np.pi * f * t) / (k + 1) for k, f in enumerate((140, 280, 420, 560)))


def frames(signal):
    data = pcm(np.concatenate([quiet(1), signal, quiet(1)]))
    return [data[i:i + 960] for i in range(0, len(data) - 959, 960)]


class ClapTests(unittest.TestCase):
    def count(self, signal):
        detector = ClapDetector()
        return sum(detector.feed(f) for f in frames(signal))

    def test_double_clap_detected_once(self):
        self.assertEqual(self.count(np.concatenate([clap(), quiet(0.35), clap()])), 1)

    def test_single_slow_and_speech_are_ignored(self):
        self.assertEqual(self.count(clap()), 0)
        self.assertEqual(self.count(np.concatenate([clap(), quiet(1.6), clap()])), 0)
        self.assertEqual(self.count(voice(3)), 0)
        self.assertEqual(self.count(np.concatenate([voice(1), clap(), voice(1)])), 0)

    def test_supervisor_double_clap_wakes_from_standby_and_reveals_hidden_orb(self):
        from epsilon.runtime import Supervisor
        runtime = Supervisor(Settings())
        runtime._wake_recognizer = Mock(AcceptWaveform=Mock(return_value=False))
        woke = []
        runtime._wake = lambda: woke.append(True)
        for f in frames(np.concatenate([clap(), quiet(0.3), clap()])):
            runtime._audio(f)
        self.assertEqual(woke, [True])
        runtime.mode, runtime.hidden = "awake", True
        runtime._vad = Mock(is_speech=Mock(return_value=False))
        runtime._clap.reset()
        for f in frames(np.concatenate([clap(), quiet(0.3), clap()])):
            runtime._audio(f)
        self.assertFalse(runtime.hidden)


class GroupTests(unittest.TestCase):
    def test_solo_mode_answers_everything(self):
        self.assertTrue(Room().addressed("what's the weather"))

    def test_group_mode_needs_name_or_quick_followup(self):
        room = Room(followup_seconds=6)
        room.enabled = True
        self.assertFalse(room.addressed("did you see the game last night", now=100))
        self.assertTrue(room.addressed("Epsilon, what's two plus two", now=100))
        self.assertTrue(room.addressed("hey jarvis play something", now=100))
        room.last_reply_at = 100
        self.assertTrue(room.addressed("and what about tomorrow", "mic", now=104))
        self.assertFalse(room.addressed("and what about tomorrow", "call", now=104))
        self.assertFalse(room.addressed("and what about tomorrow", "mic", now=110))

    def test_mode_commands(self):
        self.assertEqual(parse_command("Epsilon, enable group mode"), ("group", True))
        self.assertEqual(parse_command("I'm with friends"), ("group", True))
        self.assertEqual(parse_command("turn off group mode"), ("group", False))
        self.assertEqual(parse_command("join the discord call"), ("call", True))
        self.assertEqual(parse_command("stop listening to the call"), ("call", False))
        self.assertIsNone(parse_command("call mom"))

    def test_strip_name(self):
        room = Room()
        self.assertEqual(room.strip_name("Hey Epsilon, what time is it?"), "what time is it?")
        self.assertEqual(room.strip_name("ask epsilon later"), "ask epsilon later")


class FakeSpeech:
    def __init__(self):
        self.messages = []
    def bind(self, turn):
        pass
    def heard(self, turn):
        return ""
    def enqueue_sentence(self, text, turn=None):
        self.messages.append(text)


def bare_brain(tmp):
    b = Brain.__new__(Brain)
    b.config = Settings()
    b.epoch = mp.get_context("spawn").Value("i", 1)
    b.turn = 1
    b.history = []
    b.last_turn = None
    b.pending_confirmation = None
    b.history_path = Path(tmp) / "conversation.json"
    b.reminders = Reminders(Path(tmp) / "reminders.json")
    b.tts = FakeSpeech()
    b.events = []
    b.emit = lambda *args: b.events.append(args)
    b.model = "test"
    b.room = Room()
    return b


class BrainRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = bare_brain(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_hide_and_show_are_instant(self):
        self.assertTrue(is_hide("Epsilon, hide.") and is_hide("hide yourself") and not is_hide("hide and seek"))
        self.assertTrue(is_show("show yourself") and is_show("wake up"))
        with patch.object(self.brain, "_tokens") as model:
            self.brain.process("hide", 1)
            self.brain.process("show yourself", 1)
        model.assert_not_called()
        hidden = [e[2] for e in self.brain.events if e[0] == "hidden"]
        self.assertEqual(hidden, [True, False])

    def test_group_and_call_toggles(self):
        self.brain.process("join the discord call", 1)
        self.assertTrue(self.brain.room.enabled and self.brain.room.call)
        self.assertIn(("call", 1, True), self.brain.events)
        self.brain.process("turn off group mode", 1)
        self.assertFalse(self.brain.room.enabled)
        self.assertIn(("call", 1, False), self.brain.events)

    def test_time_and_media_skip_the_model(self):
        with patch.object(self.brain, "_tokens") as model, \
                patch.object(desktop, "control_media", return_value="Toggled media playback.") as media:
            self.brain.process("What time is it?", 1)
            self.brain.process("pause", 1)
        model.assert_not_called()
        media.assert_called_once_with("pause")
        self.assertTrue(self.brain.tts.messages[0].startswith("It is"))

    def test_fragment_never_runs_a_media_action(self):
        with patch.object(self.brain, "_run_agent") as planner, patch.object(desktop, "control_media") as media:
            self.brain.process("the music.", 1)
            media.assert_not_called()
            planner.assert_not_called()
            self.assertIn("pause, play, or identify", self.brain.tts.messages[-1])

    def test_passive_suggestions_and_exit(self):
        self.brain.process("listen passively", 1)
        self.assertTrue(self.brain.room.passive)
        self.brain.room.ambient_lines.append("Something overheard")
        for raw, expected in [('{"speak":false,"suggestion":"ignore"}', ""),
                              ('{"speak":true,"suggestion":"Try the backup."}', "Try the backup."), ("invalid", "")]:
            with patch.object(self.brain, "_tokens", return_value=iter([raw])):
                self.assertEqual(self.brain.ambient_suggestion("background"), expected)
        self.brain.process("normal conversation", 1)
        self.assertFalse(self.brain.room.passive)
        self.assertFalse(self.brain.room.ambient_lines)

    def test_logged_volume_corrections_feedback_and_screen_reset(self):
        b = self.brain
        with patch.object(desktop, "set_system_volume", side_effect=lambda n: f"System volume set to {n} percent.") as setter, \
                patch.object(b, "_run_agent") as planner, patch.object(b, "_look") as look:
            for phrase in ("Turn down the volume at 30%.", "Okay, bring it back to 50%.",
                           "Okay you're still struggling regarding that one.",
                           "No, don't. I said you are struggling on that one.",
                           "because I adjusted it myself. You keep muting it.",
                           "volume to 50% 30%", "the screen that I am looking at right now. Take a look."):
                b.process(phrase, 1)
            self.assertEqual([c.args[0] for c in setter.call_args_list], [30, 50])
            self.assertIn("Which volume percentage should I use, sir?", b.tts.messages)
            self.assertEqual(look.call_args.args[0], "Describe what is visible in the current screen.")
            planner.assert_not_called()

    def test_look_phrases_route_to_vision(self):
        for phrase in ("look at my screen", "Can you look at my screen and tell me what's wrong",
                       "what's on my screen", "what do you see", "take a look at this", "read this window"):
            self.assertTrue(LOOK_RE.search(phrase.lower()), phrase)
        for phrase in ("read my emails", "look up the weather", "what's on my calendar"):
            self.assertFalse(LOOK_RE.search(phrase.lower()), phrase)
        with patch.object(self.brain, "_look") as look:
            self.brain.process("look at my screen", 1)
        look.assert_called_once()

    def test_action_hint_skips_planner_for_plain_chat(self):
        for chat in ("how are you", "tell me a joke about physics", "thanks, that's helpful",
                     "explain black holes simply", "I think it went well"):
            self.assertIsNone(ACTION_HINT.search(chat), chat)
        for action in ("open notepad", "what's on my calendar", "turn the volume up", "email John",
                       "save this as hello.cpp and run it", "what's 12 x 4"):
            self.assertIsNotNone(ACTION_HINT.search(action), action)

    def test_classifier_keeps_chat_off_the_planner_and_catches_indirect_requests(self):
        b = self.brain
        streams = [iter(['{"needs_tool": false}']), iter(["Very ", "well, sir. ", "Quite so."])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)) as model, \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("how are you", 1)
        planner.assert_not_called()
        # The understanding call is small and schema-constrained (route + standalone rewrite).
        self.assertLessEqual(model.call_args_list[0].kwargs["limit"], 90)
        self.assertIn("route", model.call_args_list[0].kwargs["format"]["properties"])
        self.assertEqual(" ".join(b.tts.messages), "Very well, sir. Quite so.")
        b.tts.messages.clear()
        with patch.object(b, "_tokens", return_value=iter(['{"needs_tool": true}'])), \
                patch.object(b, "_llm_try_dispatch_tool", return_value="Brightness set to 40 percent.") as planner:
            b.process("my eyes hurt from this glare", 1)
        planner.assert_called_once()
        self.assertEqual(b.tts.messages, ["On it, sir.", "Brightness set to 40 percent."])

    def test_classifier_failure_falls_back_to_chat(self):
        b = self.brain
        streams = [iter(["not json"]), iter(["Hello, sir."])]
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: streams.pop(0)), \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("hello there", 1)
        planner.assert_not_called()
        self.assertEqual(b.tts.messages, ["Hello, sir."])

    def test_confirmation_accepts_result_objects_and_denials(self):
        b = self.brain
        action = Mock(return_value=Result(True, "Sent your email to a@b.co.", True))
        action.__name__ = "gmail_send"
        b.pending_confirmation = (time.monotonic() + 30, action, (), {})
        b.process("yes send it", 1)
        action.assert_called_once()
        self.assertEqual(b.tts.messages[-1], "Sent your email to a@b.co.")
        b.pending_confirmation = (time.monotonic() + 30, action, (), {})
        b.process("no", 1)
        self.assertEqual(action.call_count, 1)
        self.assertIn("Cancelled", b.tts.messages[-1])

    def test_remote_call_speaker_cannot_trigger_tools(self):
        b = self.brain
        with patch.object(b, "_tokens", return_value=iter(["Hello there."])) as model, \
                patch.object(b, "_llm_try_dispatch_tool") as planner:
            b.process("open my email", 1, source="call")
        planner.assert_not_called()
        system = model.call_args.args[0][0]["content"]
        self.assertIn("not the owner", system)
        self.assertNotIn("User memories", system)


class Env:
    def __init__(self):
        self.calls = []
    def begin(self): pass
    def observe(self): return {"now": "Monday 2026-11-30 10:00"}
    def get_time(self):
        """Current time."""
        self.calls.append("time")
        return Result(True, "It is 10:00 AM.", True)
    def gmail_send(self, to: str, subject: str, body: str):
        """Send."""
        self.calls.append(("send", to))
        return Result(True, f"Sent your email to {to}.", True)
    def preview(self, name, args):
        return f"I'll email {args['to']}. Say confirm to send."
    def tools(self, domains, agent):
        return {"get_time": self.get_time, "gmail_send": self.gmail_send}
    def execute(self, name, fn, args): return fn(**args)


class AgentUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, history=[], pending_confirmation=None,
                                     emit=Mock(), on_plan=Mock())
        self.env = Env()
        self.agent = SemanticAgent(self.brain, self.env, Path(self.tmp.name) / "context.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_argument_free_tool_needs_one_model_call(self):
        intent = {"mode": "action", "domains": ["system"], "goal": "time", "topic": "",
                  "steps": [{"instruction": "Get the time", "tool": "get_time"}]}
        with patch.object(self.agent, "_json", side_effect=[intent]) as model:
            self.assertEqual(self.agent.run("what's the time"), "It is 10:00 AM.")
        self.assertEqual(model.call_count, 1)
        self.brain.on_plan.assert_called_once()

    def test_unrequested_save_step_is_dropped(self):
        saved = []
        self.env.save_document = lambda path: saved.append(path) or Result(True, "Saved.", True)
        tools = self.env.tools
        self.env.tools = lambda domains, agent: dict(tools(domains, agent), save_document=self.env.save_document)
        intent = {"mode": "action", "domains": ["system"], "goal": "time", "topic": "",
                  "steps": [{"instruction": "Get the time", "tool": "get_time"},
                            {"instruction": "Save it", "tool": "save_document"}]}
        with patch.object(self.agent, "_json", side_effect=[intent]):
            self.assertEqual(self.agent.run("what's the time"), "It is 10:00 AM.")
        self.assertEqual(saved, [])

    def test_send_waits_for_spoken_confirmation(self):
        intent = {"mode": "action", "domains": ["google"], "goal": "email", "topic": "",
                  "steps": [{"instruction": "Send the email", "tool": "gmail_send"}]}
        act = {"decision": "act", "finish_after_action": True,
               "next_action": {"tool": "gmail_send", "args": {"to": "a@b.co", "subject": "Hi", "body": "Hello"}}}
        with patch.object(self.agent, "_json", side_effect=[intent, act]):
            reply = self.agent.run("email a@b.co saying hello")
        self.assertIn("Say confirm", reply)
        self.assertEqual(self.env.calls, [])
        _, action, args, kwargs = self.brain.pending_confirmation
        self.assertEqual(action.__name__, "gmail_send")
        self.assertTrue(action(*args, **kwargs).ok)
        self.assertEqual(self.env.calls, [("send", "a@b.co")])

    def test_unreadable_planner_output_is_retried(self):
        self.brain._tokens = Mock(side_effect=[iter(['{"mode": "act']), iter(['{"mode": "chat"}'])])
        self.assertEqual(self.agent._json("p", {}, {}, 50), {"mode": "chat"})
        self.assertEqual(self.brain._tokens.call_args_list[1].kwargs["limit"], 100)


class SaveAndRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, history=[], pending_confirmation=None, emit=Mock())
        self.agent = SemanticAgent(brain, Mock(), Path(self.tmp.name) / "context.json")
        self.env = WindowsEnvironment(brain)
        self.env.agent = self.agent

    def tearDown(self):
        self.tmp.cleanup()

    def test_code_files_save_with_their_extension_and_without_fences(self):
        self.agent.state["artifact"] = "Here you go:\n```cpp\n#include <iostream>\nint main(){std::cout<<\"hi\";}\n```"
        target = Path(self.tmp.name) / "hello_world.cpp"
        result = self.env.save_document(str(target))
        self.assertTrue(result.ok and result.verified, result.message)
        self.assertTrue(target.read_text().startswith("#include <iostream>"))
        self.assertEqual(self.agent.state["last_document"], str(target))

    def test_unknown_extension_and_existing_file_ask_instead_of_failing(self):
        self.agent.state["artifact"] = "text"
        self.assertTrue(self.env.save_document(str(Path(self.tmp.name) / "x.exe")).data.get("clarification"))
        existing = Path(self.tmp.name) / "keep.txt"
        existing.write_text("keep")
        result = self.env.save_document(str(existing))
        self.assertTrue(result.data.get("clarification"))
        self.assertEqual(existing.read_text(), "keep")

    @unittest.skipUnless(shutil.which("g++"), "g++ not installed")
    def test_compile_errors_are_reported_without_opening_a_console(self):
        broken = Path(self.tmp.name) / "broken.cpp"
        broken.write_text("int main( { return 0; }")
        import subprocess
        with patch("subprocess.Popen", wraps=subprocess.Popen) as popen:  # g++ itself still runs
            result = self.env.run_file(str(broken))
        self.assertFalse(result.ok)
        self.assertIn("didn't compile", result.message)
        self.assertFalse([c for c in popen.call_args_list if c.args and c.args[0][:1] == ["cmd"]])

    def test_run_defaults_to_last_saved_file(self):
        script = Path(self.tmp.name) / "hello.py"
        script.write_text("print('hi')")
        self.agent.state["last_document"] = str(script)
        with patch("subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            result = self.env.run_file("")
        self.assertTrue(result.ok)
        command = popen.call_args.args[0]
        import sys
        self.assertEqual(command[0], sys.executable)
        self.assertEqual(command[-1], str(script))

    def test_process_names_resolve_to_apps(self):
        self.assertEqual(desktop._resolve_writing_target("Notepad.exe"), "notepad")


class GoogleTests(unittest.TestCase):
    def test_dates_and_times(self):
        from datetime import date
        today = date(2026, 11, 30)  # a Monday
        self.assertEqual(google_apps.parse_day("tomorrow", today), date(2026, 12, 1))
        self.assertEqual(google_apps.parse_day("friday", today), date(2026, 12, 4))
        self.assertEqual(google_apps.parse_day("monday", today), date(2026, 12, 7))
        moment = google_apps.parse_when("2026-12-01T15:30", today)
        self.assertEqual((moment.hour, moment.minute), (15, 30))
        self.assertEqual(google_apps.parse_when("tomorrow at 3pm", today).hour, 15)
        with self.assertRaises(ValueError):
            google_apps.parse_when("whenever", today)

    def test_not_connected_is_a_spoken_hint(self):
        with patch.object(google_apps, "TOKEN_FILE", Path(tempfile.gettempdir()) / "missing-epsilon-token.json"):
            result = google_apps.GoogleApps({}).gmail_inbox()
        self.assertFalse(result.ok)
        self.assertIn("setup_google.py", result.message)

    def test_inbox_listing_and_reference_by_ordinal(self):
        api = Mock()
        messages = api.users.return_value.messages.return_value
        messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}, {"id": "m2"}]}
        messages.get.return_value.execute.side_effect = [
            {"threadId": "t1", "snippet": "Lunch?", "payload": {"headers": [
                {"name": "From", "value": "Alice <a@x.co>"}, {"name": "Subject", "value": "Lunch"}]}},
            {"threadId": "t2", "snippet": "Report", "payload": {"headers": [
                {"name": "From", "value": "bob@y.co"}, {"name": "Subject", "value": "Q4 report"}]}}]
        state = {}
        apps = google_apps.GoogleApps(state)
        with patch.object(apps, "_service", return_value=api):
            result = apps.gmail_inbox()
        self.assertTrue(result.ok)
        self.assertIn("from Alice, Lunch", result.message)
        self.assertEqual(apps._pick("google_messages", "second", "email")["id"], "m2")
        self.assertEqual(apps._pick("google_messages", "the report", "email")["id"], "m2")

    def test_send_preview_names_the_real_recipient(self):
        apps = google_apps.GoogleApps({})
        with patch.object(apps, "_recipient", return_value=("john@x.co", "John")):
            text = apps.preview("gmail_send", {"to": "John", "subject": "Late", "body": "Running ten minutes late."})
        self.assertIn("john@x.co", text)
        self.assertIn("confirm", text)

    def test_plain_text_body_extraction(self):
        import base64
        data = base64.urlsafe_b64encode(b"<p>Hello <b>there</b></p>").decode()
        self.assertEqual(google_apps._body_text({"mimeType": "text/html", "body": {"data": data}}), "Hello there")


class VisionTests(unittest.TestCase):
    def test_box_parsing_and_mapping(self):
        box = vision.parse_box('[{"bbox_2d": [17, 1, 39, 27], "label": "File"}]')
        self.assertEqual(box, (17, 1, 39, 27, "File"))
        self.assertEqual(vision.to_screen(box, {"left": 0, "top": 0, "width": 1920, "height": 1080}), (54, 15))
        self.assertIsNone(vision.parse_box("[]"))
        self.assertIsNone(vision.parse_box('[{"bbox_2d": [0, 0, 1000, 1000]}]'))  # whole screen is not a control

    def test_window_scope(self):
        self.assertTrue(vision.wants_window("look at this window"))
        self.assertFalse(vision.wants_window("look at my screen"))


if __name__ == "__main__":
    unittest.main()
