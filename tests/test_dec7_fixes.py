"""Unit tests for Dec 7 reliability, latency, anti-hallucination, and direct coding fixes."""
import json
import multiprocessing as mp
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from epsilon import audio_dsp, desktop, knowledge, understanding
from epsilon.actions import GUEST_REFUSAL, WindowsEnvironment
from epsilon.agent import REQUESTED_ONLY, SemanticAgent
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.group import Room
from epsilon.storage import Reminders


class FakeSpeech:
    def __init__(self):
        self.messages = []

    def bind(self, turn):
        pass

    def enqueue_sentence(self, text):
        self.messages.append(text)

    def heard(self, turn):
        return " ".join(self.messages)


def make_brain(tmp_dir, **settings):
    b = Brain.__new__(Brain)
    b.config = Settings(**settings)
    b.epoch = mp.get_context("spawn").Value("i", 1)
    b.turn = 1
    b.history = []
    b.last_turn = None
    b.pending_confirmation = None
    b.history_path = Path(tmp_dir) / "c.json"
    b.reminders = Reminders(Path(tmp_dir) / "r.json")
    b.tts = FakeSpeech()
    b.emit = Mock()
    b.model = "test"
    b.room = Room()
    b.memory = None
    b.last_sources = []
    b.speaker = "owner"
    b.speaker_fresh = True
    return b


class UnderstandingAndMemoryTests(unittest.TestCase):
    def test_understanding_rejects_assistant_voice_and_echoes(self):
        # Dec 6 log regression: understanding parroted Epsilon's previous reply as 'request'.
        raw = json.dumps({
            "request": "I don't have that stored yet. Tell me and I'll remember.",
            "act": "question", "route": "memory", "clear": True,
        })
        parsed = understanding.parse(
            raw, "what is my favorite color?",
            epsilon_said="I don't have that stored yet. Tell me and I'll remember.",
        )
        self.assertEqual(parsed["request"], "what is my favorite color?")

        raw_echo = json.dumps({
            "request": "The weather in Cebu is sunny and thirty degrees today.",
            "act": "question", "route": "chat", "clear": True,
        })
        parsed2 = understanding.parse(
            raw_echo, "really?",
            epsilon_said="The weather in Cebu is sunny and thirty degrees today.",
        )
        self.assertEqual(parsed2["request"], "really?")

    def test_multi_slot_memory_query_returns_all_matching_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            facts = [
                "The user's favorite composer is Claude Debussy.",
                "The user's favorite color is dark green.",
                "The user lives in Cebu, Philippines.",
            ]
            with patch.object(b, "_personal_facts", return_value=facts):
                handled = b._memory_command(
                    "Who is my favorite composer and what is my favorite color?",
                    "who is my favorite composer and what is my favorite color",
                )
            self.assertTrue(handled)
            spoken = " ".join(b.tts.messages)
            self.assertIn("Debussy", spoken)
            self.assertIn("dark green", spoken)

    def test_compound_memory_query_falls_through_when_nothing_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            with patch.object(b, "_personal_facts", return_value=["The user likes tea."]):
                handled = b._memory_command(
                    "Who is my favorite painter and what is my favorite planet?",
                    "who is my favorite painter and what is my favorite planet",
                )
            self.assertFalse(handled)

    def test_fast_weather_route_uses_open_meteo(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp, weather_location="Cebu, Philippines")
            with patch.object(knowledge, "weather", return_value={"place": "Cebu", "temp": 29, "sky": "partly cloudy"}) as w, \
                    patch.object(knowledge, "gather") as gather:
                b._answer_facts("What is the weather today?", 1, 0.0)
            w.assert_called_once_with("Cebu, Philippines", timeout=3.5)
            gather.assert_not_called()
            self.assertEqual(b.tts.messages, ["It's currently 29 degrees with partly cloudy in Cebu, sir."])

            # Explicit city in question overrides default weather_location.
            b.tts.messages.clear()
            with patch.object(knowledge, "weather", return_value={"place": "Tokyo", "temp": 18, "sky": "clear"}) as w, \
                    patch.object(knowledge, "gather") as gather:
                b._answer_facts("What's the weather in Tokyo right now?", 1, 0.0)
            w.assert_called_once_with("Tokyo", timeout=3.5)
            gather.assert_not_called()
            self.assertEqual(b.tts.messages, ["It's currently 18 degrees with clear in Tokyo, sir."])

            # Stored personal memory fallback when weather_location is empty.
            b.config.weather_location = ""
            b.tts.messages.clear()
            with patch.object(b, "_personal_facts", return_value=["The user lives in Davao, Philippines."]), \
                    patch.object(knowledge, "weather", return_value={"place": "Davao", "temp": 30, "sky": ""}) as w:
                b._answer_facts("How's the weather?", 1, 0.0)
            w.assert_called_once_with("Davao, Philippines", timeout=3.5)
            self.assertEqual(b.tts.messages, ["It's currently 30 degrees in Davao, sir."])


class LatencyAndFastPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = make_brain(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_polite_media_and_window_fast_paths_skip_llm(self):
        with patch.object(desktop, "control_media", return_value="Toggled playback.") as media, \
                patch.object(self.brain, "_tokens") as model:
            self.assertTrue(self.brain._quick("Could you try and play the music again?", 1, 0.0))
        media.assert_called_once_with("play")
        model.assert_not_called()

        with patch.object(desktop, "switch_to_app", return_value="Switched to Spotify.") as sw, \
                patch.object(desktop, "minimize_window", return_value="Minimized window.") as mini, \
                patch.object(self.brain, "_tokens") as model:
            self.assertTrue(self.brain._quick("Minimize Spotify now.", 1, 0.0))
        sw.assert_called_once_with("spotify")
        mini.assert_called_once_with()
        model.assert_not_called()

        # If target app is not open, do not minimize the unrelated foreground window.
        with patch.object(desktop, "switch_to_app", return_value="No open window matching spotify found."), \
                patch.object(desktop, "minimize_window") as mini:
            self.assertTrue(self.brain._quick("Minimize Spotify now.", 1, 0.0))
        mini.assert_not_called()

        with patch.object(desktop, "switch_to_app", return_value="Switched to Notepad.") as sw, \
                patch.object(desktop, "maximize_window", return_value="Maximized window.") as maxi:
            self.assertTrue(self.brain._quick("Please maximize notepad", 1, 0.0))
        sw.assert_called_once_with("notepad")
        maxi.assert_called_once_with()

        with patch.object(desktop, "close_application", return_value="Closed Microsoft Word.") as closer:
            self.assertTrue(self.brain._quick("Now exit close the MS Word.", 1, 0.0))
        closer.assert_called_once_with("word")

        with patch.object(desktop, "switch_to_app", return_value="Switched to Discord.") as sw:
            self.assertTrue(self.brain._quick("Switch to Discord please", 1, 0.0))
        sw.assert_called_once_with("discord")

    def test_close_tab_and_compound_commands_not_hijacked_by_quick_close(self):
        with patch.object(desktop, "close_application") as closer:
            self.assertFalse(self.brain._quick("Close this tab please", 1, 0.0))
            self.assertFalse(self.brain._quick("Close Word and open Notepad", 1, 0.0))
        closer.assert_not_called()

    def test_immediate_ack_fires_before_agent_and_never_duplicates(self):
        order = []
        self.brain.tts.enqueue_sentence = lambda text: (order.append(("tts", text)), self.brain.tts.messages.append(text))

        def fake_agent(text, original=None):
            order.append(("agent", text))
            self.brain.on_plan([{"tool": "create_and_run_program"}])
            return "Created 2 files."

        with patch.object(self.brain, "_llm_try_dispatch_tool", side_effect=fake_agent):
            self.brain.process("list the files in my downloads folder", 1)
        self.assertEqual(order[0][0], "tts", "cached acknowledgement plays before slow agent planning")
        self.assertEqual(order[1][0], "agent")
        self.assertEqual(self.brain.tts.messages.count("On it, sir."), 1, "on_plan does not double-ack")

    def test_speak_text_chunks_long_single_sentences_for_low_tts_latency(self):
        long_sentence = (
            "First we inspect the project folder and validate every generated source file, "
            "then we verify Python syntax before saving safely, and finally we launch the entry point in a fresh window."
        )
        self.brain._speak_text(long_sentence)
        self.assertGreaterEqual(len(self.brain.tts.messages), 2)
        for chunk in self.brain.tts.messages:
            self.assertLessEqual(len(chunk), 160)


class DirectCodingAndSafeguardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = make_brain(self.tmp.name)
        self.agent = SemanticAgent(self.brain)
        self.agent.path = Path(self.tmp.name) / "task.json"
        self.agent.state = {}
        self.env = WindowsEnvironment(self.brain)
        self.env.agent = self.agent
        self.env.hwnd = 123

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_and_run_program_writes_multi_file_project_without_notepad(self):
        target_dir = Path(self.tmp.name) / "tip_calc"
        spec = {
            "files": [
                {"path": "calc.py", "content": "def tip(bill, pct):\n    return round(bill * pct / 100.0, 2)\n"},
                {"path": "main.py", "content": "from calc import tip\nprint(tip(100, 15))\n"},
                {"path": "../escape.py", "content": "print('blocked')"},
                {"path": "bad.exe", "content": "not allowed"},
            ],
            "entry": "main.py",
        }
        with patch.object(self.brain, "_tokens", return_value=iter([json.dumps(spec)])), \
                patch.object(desktop, "prepare_writing_target") as notepad, \
                patch("subprocess.Popen") as popen:
            popen.return_value.wait.return_value = 0
            result = self.env.create_and_run_program("tip calculator", folder=str(target_dir), language="python", run=True)
        self.assertTrue(result.ok and result.verified, result.message)
        notepad.assert_not_called()
        self.assertTrue((target_dir / "main.py").is_file())
        self.assertTrue((target_dir / "calc.py").is_file())
        self.assertFalse((Path(self.tmp.name) / "escape.py").exists(), "path traversal blocked")
        self.assertFalse((target_dir / "bad.exe").exists(), "disallowed suffix blocked")
        self.assertEqual(self.agent.state["last_document"], str((target_dir / "main.py").resolve()))
        popen.assert_called_once()

    def test_create_and_run_program_repairs_python_syntax_and_backs_up_existing(self):
        target_dir = Path(self.tmp.name) / "repair_demo"
        target_dir.mkdir()
        (target_dir / "app.py").write_text("print('old')\n", encoding="utf-8")
        broken_spec = {"files": [{"path": "app.py", "content": "def greet(\n    print('hi')\n"}], "entry": "app.py"}
        fixed_code = "def greet():\n    print('hi')\ngreet()\n"
        streams = [iter([json.dumps(broken_spec)]), iter([fixed_code])]
        with patch.object(self.brain, "_tokens", side_effect=lambda *a, **k: streams.pop(0)):
            result = self.env.create_and_run_program("greeter", folder=str(target_dir), run=False)
        self.assertTrue(result.ok, result.message)
        self.assertEqual((target_dir / "app.py").read_text(encoding="utf-8").strip(), fixed_code.strip())
        self.assertEqual((target_dir / "app.py.prev").read_text(encoding="utf-8"), "print('old')\n")

    def test_guest_cannot_create_or_run_programs(self):
        self.brain.speaker = "guest"
        res1 = self.env.execute("create_and_run_program", self.agent, {"request": "hello world"})
        res2 = self.env.execute("run_file", self.agent, {"path": "main.py"})
        self.assertEqual((res1.ok, res1.message), (False, GUEST_REFUSAL))
        self.assertEqual((res2.ok, res2.message), (False, GUEST_REFUSAL))

    def test_requested_only_allows_save_and_run_for_running_python_program(self):
        user_said = "Create a program running in Python."
        self.assertTrue(REQUESTED_ONLY["save_document"].search(user_said))
        self.assertTrue(REQUESTED_ONLY["run_file"].search(user_said))

    def test_write_refuses_vs_code_and_opens_new_tab_on_dirty_notepad(self):
        with patch.object(desktop, "_get_target_app_window", return_value=123), \
                patch.object(desktop, "paste_into_focused") as paste:
            res = self.env._write("Code.exe", "print('nope')")
        self.assertFalse(res.ok)
        self.assertIn("Visual Studio Code", res.message)
        paste.assert_not_called()

        # Dirty Notepad with unrelated content gets a fresh tab (Ctrl+N) before pasting.
        editor_reads = iter(["Existing unrelated notes here.", "", "print('hello')"])
        with patch.object(desktop, "_get_target_app_window", return_value=123), \
                patch.object(desktop, "prepare_writing_target", return_value=(123, "Notepad")), \
                patch.object(self.env, "focus"), \
                patch.object(self.env, "window", return_value={"app": "notepad.exe", "title": "Untitled - Notepad", "hwnd": 123}), \
                patch.object(self.env, "_editor_text", side_effect=lambda: next(editor_reads)), \
                patch.object(desktop.pyautogui, "hotkey") as hotkey, \
                patch.object(self.env, "paste") as paste, \
                patch("time.sleep"):
            res2 = self.env._write("Notepad", "print('hello')")
        self.assertTrue(res2.ok, res2.message)
        hotkey.assert_called_with("ctrl", "n")
        paste.assert_called_once_with("print('hello')")

    def test_dec6_phone_speaker_echo_fragments_rejected(self):
        reply = "Let's see what we can do. I'll show you the music and start your playlist."
        self.assertEqual(
            audio_dsp.self_echo_verdict("Let's see what we can do.", reply, echo_risk=True, require_name=True),
            "not_addressed",
        )
        self.assertEqual(
            audio_dsp.self_echo_verdict("Let's see what we can do.", reply, echo_risk=True, require_name=False),
            "echo",
        )
        self.assertEqual(
            audio_dsp.self_echo_verdict("Epsilon, stop", reply, echo_risk=True, require_name=True, control=True),
            "accept",
        )


if __name__ == "__main__":
    unittest.main()
