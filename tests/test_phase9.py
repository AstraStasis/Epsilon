"""Phase 9: fixes from the Dec 7 09:29-09:56 live log (weather, hops, coding, understanding, voice ID, memory,
latency and the small routing/tool glitches). Every case below is a phrasing that actually failed live."""
import json
import multiprocessing as mp
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from epsilon import desktop, knowledge, understanding
from epsilon.actions import WindowsEnvironment, _inside_project
from epsilon.agent import Result, SemanticAgent, merge_program_steps
from epsilon.brain import (FORGET_FROM_MEMORY_RE, HOP_RE, quoted_dialogue, personal_slots, referenced_fact,
                           slot_matches, speech_boundary)
from epsilon.core import normalize
from epsilon.speaker_id import SpeakerTracker
from test_dec7_fixes import make_brain


class FakeResponse:
    def __init__(self, value):
        self.value = value

    def json(self):
        return self.value


class FakeClient:
    """Open-Meteo stand-in: the geocoder only knows plain place names, like the real one."""
    PLACES = {"Manila": [{"name": "Manila", "latitude": 14.6, "longitude": 121.0, "country": "Philippines",
                          "country_code": "PH", "admin1": "Metro Manila"}],
              "Springfield": [{"name": "Springfield", "latitude": 39.8, "longitude": -89.6, "country": "United States",
                               "country_code": "US", "admin1": "Illinois"},
                              {"name": "Springfield", "latitude": -27.6, "longitude": 152.9, "country": "Australia",
                               "country_code": "AU", "admin1": "Queensland"}]}

    def __init__(self):
        self.names = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        if "geocoding" in url:
            self.names.append(params["name"])
            return FakeResponse({"results": self.PLACES.get(params["name"], [])})
        return FakeResponse({"current": {"temperature_2m": 29.4, "weather_code": 2},
                             "daily": {"temperature_2m_max": [31.2], "temperature_2m_min": [25.1],
                                       "precipitation_probability_max": [40]}})


class WeatherTests(unittest.TestCase):
    def test_region_and_country_text_falls_back_to_the_city(self):
        client = FakeClient()
        with patch.object(knowledge, "_client", return_value=client):
            info = knowledge.weather("Metro Manila, Philippines")
        self.assertEqual(info["place"], "Manila")
        self.assertEqual(client.names, ["Metro Manila, Philippines", "Metro Manila", "Manila"])
        self.assertEqual(knowledge.weather_sentence(info), "It's currently 29.4 degrees with partly cloudy skies in "
                         "Manila, with a high of 31.2 and a low of 25.1 and a 40 percent chance of rain.")

    def test_country_hint_picks_the_right_same_named_place(self):
        client = FakeClient()
        with patch.object(knowledge, "_client", return_value=client):
            names, hints = knowledge.place_candidates("Springfield, Australia")
            self.assertEqual(hints, ["australia"])
            chosen = knowledge._pick_place(FakeClient.PLACES["Springfield"], hints)
        self.assertEqual(chosen["country_code"], "AU")

    def test_planner_has_a_weather_tool_that_uses_the_configured_city(self):
        with tempfile.TemporaryDirectory() as tmp:
            brain = make_brain(tmp, weather_location="Metro Manila, Philippines")
            env = WindowsEnvironment(brain)
            env.agent = SemanticAgent(brain, env, Path(tmp) / "ctx.json")
            with patch.object(knowledge, "weather", return_value={"place": "Manila", "temp": 30, "sky": "clear skies"}) as w:
                result = env.get_weather("")
        w.assert_called_once_with("Metro Manila, Philippines", timeout=3.5)
        self.assertTrue(result.ok and result.verified)
        self.assertIn("30 degrees", result.message)
        from epsilon.agent import DOMAINS
        self.assertIn("get_weather", DOMAINS["system"])
        self.assertIn("show_in_explorer", DOMAINS["files"])


class HopTests(unittest.TestCase):
    def mode(self, said):
        match = HOP_RE.fullmatch(" ".join(normalize(said).split()))
        return next((n for n in ("phone", "pc", "both", "follow_me") if match and match.group(n)), None)

    def test_dec7_phrasings_reach_the_right_device(self):
        for said in ("Transfer back my PC.", "Transfer back to my PC.", "Transfer back here in the PC.",
                     "Go back to my PC.", "Back to my PC.", "Switch to PC."):
            self.assertEqual(self.mode(said), "pc", said)
        self.assertEqual(self.mode("Switch it back to phone."), "phone")
        self.assertEqual(self.mode("send it back to my phone"), "phone")

    def test_desktop_commands_are_not_hops(self):
        for said in ("go to desktop", "switch to desktop", "go back"):
            self.assertIsNone(self.mode(said), said)


class CodingTests(unittest.TestCase):
    def test_folder_name_prefix_is_stripped_from_generated_paths(self):
        self.assertEqual(_inside_project("calc/main.py", "calc"), "main.py")
        self.assertEqual(_inside_project("Calc\\gui\\app.py", "calc"), "gui/app.py")
        self.assertEqual(_inside_project("calculator/main.py", "calc"), "calculator/main.py")
        self.assertEqual(_inside_project("main.py", "calc"), "main.py")

    def test_create_and_run_program_does_not_nest_the_project_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            brain = make_brain(tmp)
            env = WindowsEnvironment(brain)
            env.agent = SemanticAgent(brain, env, Path(tmp) / "ctx.json")
            folder = Path(tmp) / "calc"
            spec = {"files": [{"path": "calc/main.py", "content": "print('calc')\n"}], "entry": "calc/main.py"}
            with patch.object(brain, "_tokens", return_value=iter([json.dumps(spec)])):
                result = env.create_and_run_program("calculator with a GUI", folder=str(folder), run=False)
            self.assertTrue(result.ok, result.message)
            self.assertTrue((folder / "main.py").is_file())
            self.assertFalse((folder / "calc").exists())

    def test_two_program_steps_become_one(self):
        steps = [{"instruction": "Create a Python calculator app with a GUI in Desktop/calc", "tool": "create_and_run_program"},
                 {"instruction": "Ensure the app has buttons and a display", "tool": "create_and_run_program"},
                 {"instruction": "Tell me where it is", "tool": "show_in_explorer"}]
        merged = merge_program_steps(steps)
        self.assertEqual([s["tool"] for s in merged], ["create_and_run_program", "show_in_explorer"])
        self.assertIn("buttons and a display", merged[0]["instruction"])

    def test_bare_filename_means_the_file_just_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            brain = make_brain(tmp)
            env = WindowsEnvironment(brain)
            env.agent = SemanticAgent(brain, env, Path(tmp) / "ctx.json")
            made = Path(tmp) / "calc" / "main.py"
            made.parent.mkdir()
            made.write_text("print(1)\n", encoding="utf-8")
            env.agent.state["last_document"] = str(made)
            self.assertEqual(env._exact_file("main.py"), str(made.resolve()))
            self.assertEqual(env._exact_file("calc"), str(made.parent.resolve()))

    def test_file_explorer_request_shows_the_file_instead_of_running_it(self):
        brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, history=[], pending_confirmation=None, emit=Mock())
        calls = []

        class Env:
            def begin(self): pass
            def observe(self): return {"foreground": {"app": "explorer.exe", "title": "calc", "hwnd": 1}}
            def show_in_explorer(self, path: str = ""):
                """Open File Explorer at a file."""
                calls.append(path)
                return Result(True, "Opened File Explorer.", True)
            def open_path(self, path: str):
                """Open a file."""
                calls.append(("open", path))
                return Result(True, "Opened.", True)
            def tools(self, domains, agent): return {"open_path": self.open_path, "show_in_explorer": self.show_in_explorer}
            def execute(self, name, fn, args): return fn(**args)

        with tempfile.TemporaryDirectory() as tmp:
            agent = SemanticAgent(brain, Env(), Path(tmp) / "ctx.json")
            intent = {"mode": "action", "domains": ["files"], "goal": "Show the file", "topic": "", "question": "",
                      "steps": [{"instruction": "Open File Explorer at the path", "tool": "open_path"}]}
            action = {"decision": "act", "assessment": "", "message": "", "finish_after_action": True,
                      "next_action": {"tool": "show_in_explorer", "args": {"path": r"C:\x\calc\calculator.py"}}}
            with patch.object(agent, "_json", side_effect=[intent, action]):
                agent.run("Bring up the File Explorer for that path", original="Could you bring up the file explorer for that path?")
        plan = next(c.args[2] for c in brain.emit.call_args_list if c.args[0] == "plan")
        self.assertEqual([s["tool"] for s in plan["steps"]], ["show_in_explorer"])
        self.assertEqual(calls, [r"C:\x\calc\calculator.py"])


class UnderstandingGuardTests(unittest.TestCase):
    def test_assistant_answers_are_not_accepted_as_the_request(self):
        cases = [("Introduce yourself.", "I'm Epsilon, your voice assistant on your Windows PC."),
                 ("Then could you say both of my preference about that?",
                  "Your favorite artist is Ado, and your favorite color is blue."),
                 ("Do you think I would be cool?", "I think you would be cool, someone who brings calm."),
                 ("Yeah.", "Stay curious, stay grounded, and keep moving forward even when things feel uncertain. "
                           "It's not about having all the answers, but about showing up.")]
        for said, answer in cases:
            raw = json.dumps({"request": answer, "act": "statement", "route": "chat", "clear": True})
            self.assertEqual(understanding.parse(raw, said)["request"], said, said)

    def test_real_rewrites_survive(self):
        cases = [("Boss, the music.", "Pause the music."),
                 ("Transfer back my PC.", "Transfer back to my PC."),
                 ("did anyone get back to me?", "Check my inbox for new unread emails.")]
        for said, rewrite in cases:
            raw = json.dumps({"request": rewrite, "act": "request", "route": "tool", "clear": True})
            self.assertEqual(understanding.parse(raw, said)["request"], rewrite, said)


class VoiceIdTests(unittest.TestCase):
    def test_noisy_short_guest_clip_inherits_owner_and_does_not_lock_them_out(self):
        tracker = SpeakerTracker(threshold=0.58)
        self.assertEqual(tracker.resolve("owner", now=0.0, score=0.8, seconds=3.0), "mic")
        # 1.4 s clip at -0.049 (Dec 7): weak evidence, not a guest
        self.assertEqual(tracker.resolve("guest", now=5.0, score=-0.049, seconds=1.4, voiced_ratio=0.42), "mic_inherited")
        self.assertEqual(tracker.last_speaker, "owner")
        # long owner clip just under the threshold (0.532 vs 0.58)
        self.assertEqual(tracker.resolve("guest", now=9.0, score=0.532, seconds=9.3, voiced_ratio=0.7), "mic_inherited")
        self.assertEqual(tracker.resolve("unknown", now=12.0), "mic_inherited")

    def test_a_clear_guest_still_counts(self):
        tracker = SpeakerTracker(threshold=0.58)
        tracker.resolve("owner", now=0.0)
        self.assertEqual(tracker.resolve("guest", now=5.0, score=0.1, seconds=4.0, voiced_ratio=0.8), "guest")
        self.assertEqual(tracker.resolve("unknown", now=6.0), "guest")
        fresh = SpeakerTracker(threshold=0.58)
        self.assertEqual(fresh.resolve("guest", now=0.0, score=0.1, seconds=1.0), "guest")  # nobody to inherit from


class MemoryTests(unittest.TestCase):
    FACTS = ["favorite color is blue", "favorite artist is Ado", "The user is a fan of swords"]

    def test_compound_questions_find_every_slot(self):
        for said in ("And by the way, who's my favorite color, and I don't know, what's my favorite color and "
                     "who's my favorite artist?", "I mean answer both who's my favorite artist and what's my favorite color."):
            slots = personal_slots(said)
            self.assertEqual(sorted(slots), ["favorite artist", "favorite color"])
            for slot in slots:
                self.assertTrue(any(slot_matches(slot, f) for f in self.FACTS), slot)
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            with patch.object(b, "_personal_facts", return_value=self.FACTS):
                text = "I mean answer both who's my favorite artist and what's my favorite color."
                self.assertTrue(b._memory_command(text, normalize(text)))
            spoken = " ".join(b.tts.messages)
            self.assertIn("Ado", spoken)
            self.assertIn("blue", spoken)

    def test_remove_that_from_your_memory_deletes_the_discussed_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            b.history = [{"role": "user", "content": "Where did you get the information that I like swords?"},
                         {"role": "assistant", "content": "You mentioned swords earlier, so I noted it."}]
            b.memory = Mock()
            b.memory.forget.return_value = 1
            text = "Well, that's just a LLM house and everything, so remove that from your memory and..."
            with patch.object(b, "_personal_facts", return_value=self.FACTS), \
                    patch.object(desktop, "forget_fact", return_value="No fact matched.") as legacy:
                self.assertTrue(b._memory_command(text, normalize(text)))
            b.memory.forget.assert_called_once_with("The user is a fan of swords")
            legacy.assert_called_once_with("The user is a fan of swords")
            self.assertIn("forgotten", " ".join(b.tts.messages))

    def test_forget_patterns(self):
        self.assertTrue(FORGET_FROM_MEMORY_RE.search("Remove the memory that I like swords."))
        self.assertTrue(FORGET_FROM_MEMORY_RE.search("take that out of your memory please"))
        self.assertFalse(FORGET_FROM_MEMORY_RE.search("copy it to my memory stick"))
        self.assertEqual(referenced_fact(self.FACTS, "I like swords"), "The user is a fan of swords")
        self.assertIsNone(referenced_fact(self.FACTS, "the weather today"))

    def test_guest_cannot_erase_memories(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            b.speaker = "guest"
            b.memory = Mock()
            text = "remove that from your memory"
            self.assertTrue(b._memory_command(text, normalize(text)))
            b.memory.forget.assert_not_called()


class LatencyTests(unittest.TestCase):
    def test_fact_learning_waits_until_the_user_goes_quiet(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            b.memory = Mock()
            b.memory.add_fact.return_value = True
            b.LEARN_IDLE_SECONDS = 0.6
            b._active_at = time.monotonic()  # a turn just happened
            calls = []
            with patch.object(b, "_background_json", side_effect=lambda *a: calls.append(time.monotonic()) or {"facts": []}):
                b._learn_from("I love hiking in the mountains on weekends")
                time.sleep(0.25)
                self.assertEqual(calls, [])  # still inside the quiet window: Ollama stays free for the next turn
                deadline = time.monotonic() + 3
                while not calls and time.monotonic() < deadline:
                    time.sleep(0.05)
                # Phase 12: the statement waits on disk until learned; let the thread clear it before cleanup
                while b._learn_path().exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
            self.assertEqual(len(calls), 1)
            self.assertFalse(b._learn_path().exists())

    def test_streamed_replies_split_at_clauses(self):
        self.assertEqual(speech_boundary("Honestly, the best thing is rest. More").start(), 33)
        self.assertIsNone(speech_boundary("Honestly, that"))
        self.assertIsNotNone(speech_boundary("Stay curious about everything around you, and"))
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            reply = ("Honestly, the best thing you can do right now is take a short break. Stay curious, stay grounded, "
                     "and keep moving forward even when things feel uncertain because it is not about having all the "
                     "answers but about showing up for the people around you every single day.")
            spoken = b._speak_stream(iter(reply[i:i + 5] for i in range(0, len(reply), 5)), 1, 0.0)
        self.assertEqual(spoken, reply)
        self.assertTrue(all(len(m) <= 120 for m in b.tts.messages), b.tts.messages)
        self.assertEqual(b.tts.messages[0], "Honestly, the best thing you can do right now is take a short break.")


class SmallRoutingTests(unittest.TestCase):
    def test_acknowledgement_is_not_sent_to_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            b._quick = lambda *a: False
            b._start_prefetch = lambda *a: None
            b._learn_from = lambda text: None

            def route(text):
                b._understood = {"request": "Okay, that's cool.", "act": "statement", "route": "facts", "clear": True}
                return "facts"
            with patch.object(b, "_route", side_effect=route), patch.object(b, "_answer_facts") as facts, \
                    patch.object(b, "_chat") as chat:
                b.process("Okay, that's cool.", 1)
            facts.assert_not_called()
            chat.assert_called_once()

    def test_quoted_dialogue_is_not_withheld_but_titles_are(self):
        self.assertTrue(quoted_dialogue("That's not a tool. That's a friend."))
        self.assertFalse(quoted_dialogue("Where Is My Mind?"))
        self.assertFalse(quoted_dialogue("Koi no Uta"))
        with tempfile.TemporaryDirectory() as tmp:
            b = make_brain(tmp)
            guard = b._title_guard([{"role": "user", "content": "What would people say?"}])
            self.assertTrue(guard("They'd say, \u201cThat\u2019s not a tool. That\u2019s a friend.\u201d"))
            self.assertFalse(guard("You might like \u201cKoi no Uta\u201d by her."))


if __name__ == "__main__":
    unittest.main()
