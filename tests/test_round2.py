"""Fixes from the first real-use session: calendar references, email search, group-mode escape hatches, startup."""
import multiprocessing as mp
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import numpy as np
from epsilon import google_apps, desktop
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.group import Room
from epsilon.speech import Speech
from epsilon.storage import Reminders
from epsilon.worker import always_heard


def calendar_api(items):
    api = Mock()
    events = api.events.return_value
    events.list.return_value.execute.return_value = {"items": items}
    events.insert.return_value.execute.return_value = {"id": "new1"}
    return api, events


class CalendarReferenceTests(unittest.TestCase):
    def test_delete_that_right_after_creating(self):
        apps = google_apps.GoogleApps({})
        api, events = calendar_api([])
        with patch.object(apps, "_service", return_value=api):
            self.assertTrue(apps.calendar_add_event("Game time", "2026-11-30T15:00").ok)
            self.assertIn("Game time", apps.preview("calendar_delete_event", {"event": "that"}))
            self.assertTrue(apps.calendar_delete_event("that").ok)
        events.delete.assert_called_once_with(calendarId="primary", eventId="new1")

    def test_event_found_by_name_without_listing_first(self):
        apps = google_apps.GoogleApps({})
        api, events = calendar_api([
            {"id": "a", "summary": "Standup", "start": {"dateTime": "2026-12-01T09:00:00+08:00"}},
            {"id": "b", "summary": "Game time", "start": {"dateTime": "2026-11-30T15:00:00+08:00"}}])
        with patch.object(apps, "_service", return_value=api):
            result = apps.calendar_delete_event("that scheduled game time thing at 3pm")
        self.assertTrue(result.ok, result.message)
        events.delete.assert_called_once_with(calendarId="primary", eventId="b")

    def test_ambiguous_name_asks_with_numbers_then_number_works(self):
        apps = google_apps.GoogleApps({})
        api, events = calendar_api([
            {"id": "a", "summary": "Game night", "start": {"dateTime": "2026-12-01T19:00:00+08:00"}},
            {"id": "b", "summary": "Game time", "start": {"dateTime": "2026-11-30T15:00:00+08:00"}}])
        with patch.object(apps, "_service", return_value=api):
            first = apps.calendar_delete_event("game")
            self.assertTrue(first.data.get("clarification"))
            self.assertIn("1:", first.message)
            self.assertTrue(apps.calendar_delete_event("2").ok)
        events.delete.assert_called_once_with(calendarId="primary", eventId="b")


class GmailSearchTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.messages = self.api.users.return_value.messages.return_value
        self.messages.get.return_value.execute.return_value = {"threadId": "t", "snippet": "", "payload": {"headers": [
            {"name": "From", "value": "noreply@e-soa.convergeict.com"}, {"name": "Subject", "value": "Service Invoice"}]}}

    def test_model_style_query_is_cleaned_then_relaxed(self):
        self.messages.list.return_value.execute.side_effect = [{"messages": []}, {"messages": [{"id": "m1"}]}]
        apps = google_apps.GoogleApps({})
        with patch.object(apps, "_service", return_value=self.api):
            result = apps.gmail_search("from:converge subject:'billing' is:unread")
        queries = [c.kwargs["q"] for c in self.messages.list.call_args_list]
        self.assertEqual(queries[0], 'from:converge subject:"billing" is:unread')
        self.assertEqual(queries[1], "converge billing")
        self.assertIn("from convergeict, Service Invoice", result.message)

    def test_nothing_found_is_honest(self):
        self.messages.list.return_value.execute.return_value = {"messages": []}
        apps = google_apps.GoogleApps({})
        with patch.object(apps, "_service", return_value=self.api):
            result = apps.gmail_search("Converge billing statement")
        self.assertIn("couldn't find any emails matching Converge billing statement", result.message)
        self.assertNotIn("unread", result.message)

    def test_sender_names_not_addresses(self):
        self.assertEqual(google_apps._sender_name("noreply@e-soa.convergeict.com"), "convergeict")
        self.assertEqual(google_apps._sender_name('"Alice" <a@x.co>'), "Alice")
        self.assertEqual(google_apps._sender_name("bob@y.co"), "bob")


class GroupEscapeTests(unittest.TestCase):
    def test_control_phrases_always_heard(self):
        for phrase in ("Stand by.", "standby", "Are you there?", "group mode off", "hide", "show yourself"):
            self.assertTrue(always_heard(phrase), phrase)
        self.assertFalse(always_heard("did you watch the game"))


class FakeSpeech:
    def __init__(self):
        self.messages = []
    def bind(self, turn): pass
    def heard(self, turn): return ""
    def enqueue_sentence(self, text, turn=None): self.messages.append(text)


class BrainFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        b = self.brain = Brain.__new__(Brain)
        b.config, b.epoch, b.turn, b.history, b.last_turn = Settings(), mp.get_context("spawn").Value("i", 1), 1, [], None
        b.pending_confirmation, b.history_path = None, Path(self.tmp.name) / "c.json"
        b.reminders, b.tts, b.emit, b.model, b.room = Reminders(Path(self.tmp.name) / "r.json"), FakeSpeech(), Mock(), "t", Room()

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_known_app_is_instant(self):
        with patch.object(desktop, "open_application", return_value="Opened File Explorer.") as opener, \
                patch.object(self.brain, "_tokens") as model:
            self.brain.process("Can you open file explorer for me?", 1)
        opener.assert_called_once_with("file explorer")
        model.assert_not_called()

    def test_reports_are_spoken_sentence_by_sentence(self):
        # ("check my email" now reads the inbox directly, so a planner-routed request is used here.)
        with patch.object(self.brain, "_llm_try_dispatch_tool", return_value="2 files. 1: notes.txt. 2: report.docx."):
            self.brain.process("list the files in my downloads folder", 1)
        self.assertEqual(self.brain.tts.messages, ["On it, sir.", "2 files.", "1: notes.txt.", "2: report.docx."])

    def test_self_knowledge_mentions_discord_audio_truthfully(self):
        system = self.brain._build_messages()[0]["content"]
        self.assertIn("virtual audio cable", system)
        self.assertIn("Google Calendar", system)


class BackgroundVoiceLoadTests(unittest.TestCase):
    def test_cached_phrase_plays_while_model_still_loading(self):
        release = threading.Event()
        def slow_loader(config):
            release.wait(5)
            return (lambda text, stop=None: iter([np.zeros(240, np.float32)])), 24000
        played = []
        with patch.dict("epsilon.speech.__dict__", {"_load_pocket": slow_loader}), \
                patch.object(Speech, "_play", lambda self: None):
            speech = Speech(Settings(tts_backend="pocket"), mp.get_context("spawn").Value("i", 1), lambda *a: played.append(a))
            speech._remember("Systems online, sir.", np.zeros(4800, np.float32), persist=False)
            speech.enqueue_sentence("Systems online, sir.", 1)
            deadline = time.monotonic() + 2
            while speech.audio.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(speech.model_ready.is_set())
            self.assertFalse(speech.audio.empty())  # cached audio was handed to playback before the model loaded
            release.set()
            self.assertTrue(speech.model_ready.wait(2))
            speech.close()


if __name__ == "__main__":
    unittest.main()
