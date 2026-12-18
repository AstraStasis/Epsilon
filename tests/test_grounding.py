"""Grounded facts, long-term memory and the handoff fixes. Deterministic: saved source excerpts, scripted model."""
from datetime import date, datetime
import json
import multiprocessing as mp
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from epsilon import knowledge, google_apps, desktop
from epsilon.brain import Brain
from epsilon.core import Cancelled, Settings, advance, is_sleep, is_stop
from epsilon.group import Room
from epsilon.knowledge import Source, check_answer
from epsilon.memory import LongTermMemory
from epsilon.storage import Reminders

# Saved public-source excerpts (test fixtures, not special cases in the code).
ADO = Source("Wikipedia", "Ado (singer)", "https://en.wikipedia.org/wiki/Ado_(singer)",
             'Ado (born October 24, 2002) is a Japanese singer. In 2020, at the age of 17, she made her debut with '
             '"Usseewa", which peaked at number 1 on the Billboard Japan Hot 100.', 1.0, "wikipedia")
LEMON = Source("Wikipedia", "Lemon (Kenshi Yonezu song)", "https://en.wikipedia.org/wiki/Lemon_(Kenshi_Yonezu_song)",
               '"Lemon" is a song by Japanese singer-songwriter Kenshi Yonezu, released in 2018.', 1.0, "wikipedia")
HOLIDAY = Source("Nager.Date public holiday data", "Public holidays 2026 (PH)", "https://date.nager.at",
                 "Public holidays in PH on 2026-11-30 (Monday): 2026-11-30 (Monday): Bonifacio Day "
                 "(Araw ni Gat Andres Bonifacio), Public holiday", 1.0, "holiday")


def answer(text, supported=True, ids=(1,)):
    return iter([json.dumps({"answer": text, "supported": supported, "source_ids": list(ids)})])


class Speech:
    def __init__(self):
        self.lines = []
    def bind(self, turn): pass
    def heard(self, turn): return ""
    def enqueue_sentence(self, text, turn=None): self.lines.append(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        b = self.brain = Brain.__new__(Brain)
        b.config, b.model = Settings(), "test"
        b.epoch, b.turn, b.history, b.last_turn = mp.get_context("spawn").Value("i", 1), 1, [], None
        b.pending_confirmation, b.history_path = None, Path(self.tmp.name) / "c.json"
        b.reminders, b.room, b.tts = Reminders(Path(self.tmp.name) / "r.json"), Room(), Speech()
        b.events = []
        b.emit = lambda *a: b.events.append(a)
        b.memory = LongTermMemory(Path(self.tmp.name) / "memory.db")
        b._start_prefetch = lambda text, turn: None

    def tearDown(self):
        self.brain.memory.close()
        self.tmp.cleanup()

    def ask(self, text, route="facts"):
        b = self.brain
        b.history.append({"role": "user", "content": text})
        b.tts.lines.clear()
        with patch.object(b, "_route", return_value=route):
            b._answer_facts(text, b.turn, time.monotonic()) if route == "facts" else None
        return " ".join(b.tts.lines)


class LatestSessionTests(Base):
    def test_cpp_generation_removes_unfenced_prose_preamble(self):
        source = '#include <iostream>\nint main() { return 0; }'
        with patch.object(self.brain, "_writer_messages", return_value=[]), \
                patch.object(self.brain, "_tokens", return_value=iter(['Hello, I am Epsilon.\n\n' + source])):
            self.assertEqual(self.brain._generate_text("Write a C++ introduction program"), source)

    def test_corrected_preferences_supersede_old_values_without_erasing_records(self):
        b = self.brain
        b.memory.add_fact("My favorite color is blue", origin="explicit", now=100)
        b.memory.add_fact("My favorite color is green", origin="explicit", now=200)
        b.memory.add_fact("The user's favorite color is blue", origin="learned", now=300)
        self.assertEqual(b.memory.facts(), ["My favorite color is green"])
        self.assertEqual(b.memory.db.execute("SELECT COUNT(*) FROM facts").fetchone()[0], 3)
        with patch.object(desktop, "get_all_memories", return_value=[]):
            b._quick("What's my favorite color?", 1, 0)
        self.assertIn("green", " ".join(b.tts.lines))
        self.assertNotIn("blue", " ".join(b.tts.lines))
        b.memory.add_fact("My favorite color is blue", origin="explicit", now=400)
        self.assertEqual(b.memory.facts(), ["My favorite color is blue"])

    def test_fast_reply_history_contains_only_delivered_audio_once(self):
        b = self.brain
        b.last_turn = 1
        b._say("First sentence. Undelivered sentence.")
        b.tts.heard = lambda turn: "First sentence."
        b.commit_heard()
        b.commit_heard()
        self.assertEqual(b.history, [{"role": "assistant", "content": "First sentence."}])

    def test_personal_recall_survives_reopening_database_without_routing(self):
        b = self.brain
        b.memory.add_fact("My favorite color is blue", origin="explicit")
        b.memory.close()
        b.memory = LongTermMemory(Path(self.tmp.name) / "memory.db")
        with patch.object(desktop, "get_all_memories", return_value=[]), \
                patch.object(b, "_route") as route, patch.object(b, "_run_agent") as agent:
            b.process("You have it in your memory. What's my favorite color?", 1)
        self.assertIn("blue", " ".join(b.tts.lines))
        route.assert_not_called()
        agent.assert_not_called()

    def test_legacy_saved_color_is_retrieved_and_unknown_is_not_invented(self):
        with patch.object(desktop, "get_all_memories", return_value=["favorite color is blue"]):
            self.assertTrue(self.brain._quick("What's my favorite colour?", 1, 0))
            self.assertIn("blue", " ".join(self.brain.tts.lines))
            self.brain.tts.lines.clear()
            self.assertTrue(self.brain._quick("What's my favorite artist?", 1, 0))
            self.assertIn("don't have that stored", " ".join(self.brain.tts.lines))

    def test_suffix_remember_is_persisted_immediately(self):
        with patch.object(desktop, "remember_fact") as save:
            self.assertTrue(self.brain._quick("Okay, my favorite color is blue. Remember that", 1, 0))
        save.assert_called_once_with("my favorite color is blue")
        self.assertIn("my favorite color is blue", self.brain.memory.facts())

    def test_alarm_is_really_set_and_never_changes_volume(self):
        # Phase 12: alarms are kept with reminders and wake Epsilon from standby (they used to be refused).
        with patch.object(self.brain, "_route") as route, patch.object(desktop, "set_system_volume") as volume:
            self.brain.process("set an alarm at 10 p.m", 1)
        route.assert_not_called()
        volume.assert_not_called()
        alarms = self.brain.reminders.timers()
        self.assertEqual(len(alarms), 1)
        self.assertEqual(datetime.fromtimestamp(alarms[0]["trigger_time"]).strftime("%H:%M"), "22:00")
        self.assertIn("Alarm set for 10:00 PM", " ".join(self.brain.tts.lines))

    def test_nightlight_does_not_change_dark_mode(self):
        with patch("epsilon.computer.open_settings_page", return_value="Opened night light settings.") as settings, \
                patch("epsilon.computer.set_dark_mode") as dark:
            self.brain.process("Turn on the nightlight instead of dark mode", 1)
        settings.assert_called_once_with("night light")
        dark.assert_not_called()
        self.assertIn("haven't changed", " ".join(self.brain.tts.lines))

    def test_occasion_resolves_yesterdays_date(self):
        with patch("epsilon.google_apps.parse_day", return_value=date(2026, 11, 30)) as day:
            self.assertEqual(self.brain._holiday_day("What was the occasion in the Philippines yesterday?"), date(2026, 11, 30))
        day.assert_called_once_with("yesterday")

    def test_recall_response_is_bounded(self):
        for i in range(10):
            self.brain.memory.add_episode("Ado discussion " * 100, i, i + 1)
        self.assertTrue(self.brain._quick("What did we talk about earlier?", 1, 0))
        self.assertLess(len(" ".join(self.brain.tts.lines)), 650)

    def test_legacy_memory_preserves_sparse_keys_and_corrupt_files(self):
        path = Path(self.tmp.name) / "legacy.json"
        path.write_text(json.dumps({"fact_0": "first", "fact_2": "keep me"}))
        with patch.object(desktop, "MEMORY_FILE", str(path)):
            desktop.remember_fact("new preference")
            self.assertIn("keep me", desktop.get_all_memories())
            path.write_text("broken JSON")
            with self.assertRaises(json.JSONDecodeError):
                desktop.remember_fact("must not overwrite")
            self.assertEqual(path.read_text(), "broken JSON")


class ClaimCheckTests(unittest.TestCase):
    def test_adversarial_answers_lose_unsupported_claims(self):
        evidence = ADO.text
        self.assertEqual(check_answer("Her debut was \"Usseewa\" in 2020, sir.", evidence)[1], [])
        self.assertIn("Lemon", check_answer("One of her famous songs is Lemon.", evidence)[1])
        self.assertIn("Aim", check_answer("Ado debuted in 2020 with Aim.", evidence)[1])
        self.assertIn("2019", check_answer("She debuted in 2019.", evidence)[1])
        kept, removed = check_answer("Ado is a Japanese singer. She also wrote Lemon.", evidence)
        self.assertEqual(kept, "Ado is a Japanese singer.")
        self.assertEqual(removed, ["Lemon"])

    def test_actor_is_not_accepted_as_the_character(self):
        cast = "Dear Friend (2026) cast: Kaito Ishikawa, Asami Seto, Sora Amamiya, with every character they play."
        self.assertEqual(knowledge.role_conflicts("One character is Kaito Ishikawa.", cast, "describe one of the characters"),
                         ["Kaito Ishikawa"])
        self.assertEqual(knowledge.role_conflicts("Kaito Ishikawa voices Sakuta.", cast, "who voices the main character"), [])
        self.assertEqual(knowledge.role_conflicts("Sakuta Azusagawa is the lead.", cast + " Kaito Ishikawa as Sakuta Azusagawa.",
                                                  "one of the characters"), [])

    def test_wikipedia_rate_limit_pauses_instead_of_failing_every_question(self):
        response = Mock(status_code=429, headers={"retry-after": "40"})
        client = Mock()
        client.get.return_value = response
        with patch.object(knowledge, "_wiki_pause_until", 0.0):
            with self.assertRaises(RuntimeError):
                knowledge._wiki_get(client, {"action": "query"})
            self.assertGreater(knowledge._wiki_pause_until, time.time() + 30)
            with self.assertRaises(RuntimeError):
                knowledge._wiki_get(client, {"action": "query"})
            self.assertEqual(client.get.call_count, 1)  # no further calls while paused

    def test_accents_and_discourse_words(self):
        kept, removed = check_answer("Additionally, Kyōgen was her debut album.", "her debut album, Kyogen (2022)")
        self.assertEqual(removed, [])


class GroundedAnswerTests(Base):
    def test_unsupported_name_is_never_spoken(self):
        b = self.brain
        with patch.object(knowledge, "gather", return_value=([ADO], [], [])), \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer("One of her famous songs is Lemon.")):
            spoken = self.ask("What is one of Ado's famous songs?")
        self.assertNotIn("Lemon", spoken)
        self.assertIn("couldn't confirm", spoken)
        self.assertEqual(b.memory.recall("Ado famous songs"), [])  # nothing unsupported is learned

    def test_supported_answer_is_spoken_learned_and_cited(self):
        b = self.brain
        with patch.object(knowledge, "gather", return_value=([ADO], [], [])) as gather, \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer('Ado debuted in 2020 with "Usseewa", sir.')):
            spoken = self.ask("What was Ado's debut song?")
        gather.assert_called_once()
        self.assertTrue(spoken.startswith("Let me check, sir."))
        self.assertIn("Usseewa", spoken)
        self.assertEqual(b.memory.recall("What was Ado's debut song?")[0]["sources"][0]["publisher"], "Wikipedia")
        b.tts.lines.clear()
        b.history.append({"role": "user", "content": "Source?"})
        self.assertTrue(b._quick("Source?", b.turn, time.monotonic()))
        self.assertIn("Wikipedia's article on Ado (singer)", " ".join(b.tts.lines))

    def test_memory_answers_without_the_web_or_an_acknowledgement(self):
        b = self.brain
        b.memory.learn("What was Ado's debut song?", "Ado", 'Ado debuted with "Usseewa".', [ADO.brief()],
                       "Wikipedia: Ado (singer)\n" + ADO.text)
        with patch.object(knowledge, "gather") as gather, \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer('Her debut was "Usseewa".')):
            spoken = self.ask("What was Ado's debut song?")
        gather.assert_not_called()
        self.assertEqual(spoken, 'Her debut was "Usseewa".')

    def test_offline_abstains(self):
        b = self.brain
        with patch.object(knowledge, "gather", return_value=([], [], ["search: ConnectError", "wikipedia: ConnectError"])), \
                patch.object(b, "_tokens") as model:
            spoken = self.ask("Who directed Parasite?")
        model.assert_not_called()
        self.assertIn("couldn't reach my sources", spoken)

    def test_wrong_identity_or_conflict_abstains(self):
        b = self.brain
        with patch.object(knowledge, "gather", return_value=([LEMON], [], [])), \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer(
                    "The sources describe a different singer.", supported=False)):
            spoken = self.ask("Who is the singer Zorvaxa Quintellion?")
        self.assertIn("couldn't confirm", spoken)
        self.assertEqual(b.last_sources, [])

    def test_interrupted_lookup_speaks_nothing_further(self):
        b = self.brain
        def slow_gather(*args, **kwargs):
            advance(b.epoch)  # the user spoke over the lookup
            return [ADO], [], []
        with patch.object(knowledge, "gather", side_effect=slow_gather), patch.object(b, "_tokens") as model:
            with self.assertRaises(Cancelled):
                self.ask("What was Ado's debut song?")
        model.assert_not_called()
        self.assertEqual(b.tts.lines, ["Let me check, sir."])

    def test_holiday_uses_the_asked_date_and_country(self):
        b = self.brain
        self.assertEqual(b._holiday_day("Was November 30, 2026 a holiday here?"), date(2026, 11, 30))
        self.assertEqual(b._holiday_day("is the 30th of november a holiday"), date(date.today().year, 11, 30))
        self.assertIsNone(b._holiday_day("who won the match"))
        with patch.object(b, "_country", return_value="PH"), \
                patch.object(knowledge, "gather", return_value=([HOLIDAY], [], [])) as gather, \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer(
                    "Yes, sir. November 30, 2026 is Bonifacio Day, a public holiday.")):
            spoken = self.ask("Was November 30, 2026 a holiday here?")
        self.assertEqual(gather.call_args.kwargs["day"], date(2026, 11, 30))
        self.assertIn("Bonifacio Day", spoken)

    def test_correction_supersedes_and_rechecks_with_fresh_sources(self):
        b = self.brain
        with patch.object(knowledge, "gather", return_value=([ADO], [], [])), \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer('Ado debuted with "Usseewa".')):
            self.ask("What was Ado's debut song?")
        learned = b._facts_turn["learned"]
        b.history.append({"role": "assistant", "content": 'Ado debuted with "Usseewa".'})
        b.history.append({"role": "user", "content": "That's wrong."})
        b.tts.lines.clear()
        with patch.object(knowledge, "gather", return_value=([ADO], [], [])) as gather, \
                patch.object(b, "_tokens", side_effect=lambda *a, **k: answer('Her 2020 debut was "Usseewa".')) as model:
            self.assertTrue(b._quick("That's wrong.", b.turn, time.monotonic()))
        gather.assert_called_once()
        self.assertTrue(b.history[-2]["content"].startswith("[Superseded"))
        self.assertIn("previous answer was wrong", model.call_args.args[0][0]["content"])
        self.assertTrue(all(row["id"] != learned for row in b.memory.recall("Ado debut song")))

    def test_pronoun_without_referent_asks(self):
        b = self.brain
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: iter(['{"query": "her famous songs", "subject": ""}'])):
            spoken = self.ask("Name one of her famous songs.")
        self.assertEqual(spoken, "Which person or title do you mean, sir?")


class RoutingTests(Base):
    def test_world_questions_with_action_words_are_classified_not_planned(self):
        b = self.brain
        with patch.object(b, "_classify", return_value="facts") as classify:
            self.assertEqual(b._route("what's Ado's most famous song"), "facts")
        classify.assert_called_once()
        with patch.object(b, "_classify") as classify:
            self.assertEqual(b._route("play Ado on spotify"), "tool")
            self.assertEqual(b._route("what's on my calendar tomorrow"), "tool")
        classify.assert_not_called()

    def test_classifier_failure_still_checks_world_questions(self):
        b = self.brain
        with patch.object(b, "_tokens", side_effect=lambda *a, **k: iter(["not json"])):
            self.assertEqual(b._route("who directed Parasite"), "facts")
            self.assertEqual(b._route("good morning"), "chat")


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = LongTermMemory(Path(self.tmp.name) / "m.db")

    def tearDown(self):
        self.memory.close()
        self.tmp.cleanup()

    def test_knowledge_recall_and_expiry(self):
        m = self.memory
        m.learn("who sang Lemon", "Lemon", "Kenshi Yonezu sang Lemon.", [LEMON.brief()], LEMON.text, now=1000)
        m.learn("latest Ado news", "Ado", "Ado announced a tour.", [], "Ado announced a tour", now=1000)
        self.assertEqual(m.recall("who sang Lemon", now=2000)[0]["answer"], "Kenshi Yonezu sang Lemon.")
        later = 1000 + 2 * 86400
        self.assertEqual(m.recall("latest Ado news", now=later), [])  # time-sensitive: expired after a day
        self.assertTrue(m.recall("latest Ado news", now=later, include_expired=True)[0]["expired"])
        self.assertTrue(m.recall("who sang Lemon", now=later))  # stable facts last months

    def test_facts_dedupe_forget_and_context(self):
        m = self.memory
        self.assertTrue(m.add_fact("The user is a big fan of Ado"))
        self.assertFalse(m.add_fact("The user is a big fan of Ado."))
        m.add_episode("The user asked to move the cinema booking to 12pm on December 2.", 1000, 1100)
        context = m.context_for("when is my cinema booking")
        self.assertIn("big fan of Ado", context)
        self.assertIn("cinema booking", context)
        self.assertEqual(m.forget("fan of Ado"), 1)
        self.assertEqual(m.facts(), [])


class LearningTests(Base):
    def test_durable_statement_is_learned_in_background(self):
        b = self.brain
        done = threading.Event()
        def fake(messages, schema, limit):
            done.set()
            return {"facts": ["The user's favourite singer is Ado", "not a user fact"]}
        with patch.object(b, "_background_json", side_effect=fake):
            b._learn_from("My favourite singer is Ado, by the way")
            self.assertTrue(done.wait(2))
            time.sleep(0.1)
        self.assertEqual(b.memory.facts(), ["The user's favourite singer is Ado"])
        with patch.object(b, "_background_json") as model:
            b._learn_from("what time is it?")
            b._learn_from("open notepad now please")
        model.assert_not_called()

    def test_old_conversation_becomes_an_episode(self):
        b = self.brain
        with patch.object(b, "_background_json") as model:
            b.history = [{"role": "user", "content": f"Tell me about Ado {i}"} for i in range(31)]
            b.commit_heard()
            model.assert_not_called()
        self.assertEqual(len(b.history), 20)
        self.assertIn("Ado", b.memory.context_for("what did we say about Ado"))
        self.assertTrue(b.memory.recent_episodes())

    def test_remember_and_forget_commands(self):
        b = self.brain
        with patch.object(desktop, "remember_fact", return_value="ok") as remember, \
                patch.object(desktop, "forget_fact", return_value="Forgot it.") as forget:
            self.assertTrue(b._quick("Remember that my favourite singer is Ado", b.turn, 0))
            self.assertIn("my favourite singer is Ado", b.memory.facts())
            self.assertTrue(b._quick("Forget that my favourite singer is Ado", b.turn, 0))
        remember.assert_called_once_with("my favourite singer is Ado")
        forget.assert_called_once()
        self.assertEqual(b.memory.facts(), [])


class HandoffFixTests(unittest.TestCase):
    def test_moving_to_a_bare_time_keeps_the_event_day(self):
        old = datetime(2026, 12, 2, 18, 0).astimezone()
        self.assertEqual(google_apps.move_target("12pm", old).date(), date(2026, 12, 2))
        self.assertEqual(google_apps.move_target("2026-12-03T09:00", old).date(), date(2026, 12, 3))
        apps = google_apps.GoogleApps({"google_events": [{"id": "c", "label": "Cinema", "start": str(old)}]})
        text = apps.preview("calendar_move_event", {"event": "cinema", "new_start": "12pm"})
        day = google_apps.spoken_day(old)
        self.assertIn(f"from {day} at 6 PM to {day} at 12 PM", text)

    def test_time_and_day_pick_the_right_event(self):
        apps = google_apps.GoogleApps({"google_events": [
            {"id": "r", "label": "Rascal Does Not Dream of a Dear Friend", "start": "2026-12-02 12:00:00+08:00"}]})
        api = Mock()
        api.events.return_value.list.return_value.execute.return_value = {"items": [
            {"id": "c", "summary": "Cinema", "start": {"dateTime": "2026-12-01T12:00:00+08:00"}},
            {"id": "r", "summary": "Rascal Does Not Dream of a Dear Friend", "start": {"dateTime": "2026-12-02T12:00:00+08:00"}}]}
        real = google_apps.parse_day
        with patch.object(apps, "_service", return_value=api), \
                patch.object(google_apps, "parse_day", side_effect=lambda t, today=None: real(t, date(2026, 12, 1))):
            self.assertEqual(apps._find_event("the calendar event for today at 12 PM")["id"], "c")

    def test_standby_and_cancel_phrasings(self):
        for text in ("Okay, stand by for now.", "Forget it. Stand by.", "Stand by, stand by", "alright, standby please"):
            self.assertTrue(is_sleep(text), text)
        for text in ("don't go to sleep", "what does standby mean?", "stand by while I check"):
            self.assertFalse(is_sleep(text), text)
        self.assertTrue(is_stop("forget it") and is_stop("cancel that"))
        self.assertFalse(is_stop("stop the music"))

    def test_final_answer_is_spoken_without_the_raw_listing(self):
        from epsilon.agent import SemanticAgent
        results = [{"tool": "gmail_inbox", "ok": True, "message": "5 unread emails. 1: from Shopee..."},
                   {"tool": "answer_from_observation", "ok": True, "message": "The latest is from Shopee."}]
        self.assertEqual(SemanticAgent.summary(results), "The latest is from Shopee.")

    def test_search_results_page_is_not_treated_as_an_article(self):
        from types import SimpleNamespace
        from epsilon.actions import WindowsEnvironment
        env = WindowsEnvironment(SimpleNamespace(epoch=mp.Value("i", 1), turn=1))
        env.agent = SimpleNamespace(last_results=[{"ok": True, "tool": "browser_read", "message": "Read.",
                                                   "data": {"url": "https://www.google.com/search?q=ado", "controls": []}}],
                                    state={})
        result = env.answer_from_observation("what does the article say about her tour?")
        self.assertFalse(result.ok)
        self.assertIn("search results", result.message)

    def test_scroll_to_top_uses_home(self):
        with patch.object(desktop, "_get_target_app_window", return_value=None), \
                patch.object(desktop.pyautogui, "hotkey") as hotkey, patch.object(desktop.pyautogui, "scroll") as wheel:
            self.assertEqual(desktop.scroll_page("up", "all_the_way"), "Scrolled to the top.")
        hotkey.assert_called_once_with("ctrl", "home")
        wheel.assert_not_called()

    def test_stale_speaking_end_unblocks_call_listening(self):
        from epsilon.runtime import Supervisor
        runtime = Supervisor(Settings())
        runtime._event(("speaking", 0, True))
        self.assertTrue(runtime.speaking)
        advance(runtime.epoch)                  # a new turn cancels that reply
        runtime._event(("speaking", 0, False))  # its end now arrives with the old turn number
        self.assertFalse(runtime.speaking)

    def test_blank_word_document_from_open_step_is_reused(self):
        from types import SimpleNamespace
        from epsilon.actions import WindowsEnvironment
        env = WindowsEnvironment(SimpleNamespace(epoch=mp.Value("i", 1), turn=1))
        env.agent = SimpleNamespace(state={}, save=lambda: None)
        env.hwnd = 77
        texts = iter(["", "", "Hello"])
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(env, "window", return_value={"app": "WINWORD.EXE", "title": "Document1 - Word", "hwnd": 77}), \
                patch.object(env, "_editor_text", side_effect=lambda: next(texts)), \
                patch.object(env, "focus"), patch.object(env, "paste"), \
                patch.object(desktop, "_focus_editor_area"), \
                patch.object(desktop, "prepare_writing_target") as new_document:
            result = env._write("document", "Hello")
        new_document.assert_not_called()
        self.assertTrue(result.ok)


if __name__ == "__main__":
    unittest.main()
