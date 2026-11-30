import asyncio
import multiprocessing as mp
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from epsilon.brain import Brain
from epsilon.core import Settings, advance, Cancelled
from epsilon.storage import Reminders, read_json


class FakeSpeech:
    def __init__(self):
        self.messages = []
    def bind(self, turn):
        pass
    def heard(self, turn):
        return ""
    def enqueue_sentence(self, text):
        self.messages.append(text)


class BrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = Brain.__new__(Brain)
        b = self.brain
        b.config = Settings()
        b.epoch = mp.get_context("spawn").Value("i", 1)
        b.turn = 1
        b.history = []
        b.last_turn = None
        b.pending_confirmation = None
        b.history_path = Path(self.tmp.name) / "conversation.json"
        b.reminders = Reminders(Path(self.tmp.name) / "reminders.json")
        b.tts = FakeSpeech()
        b.emit = lambda *args: None
        b.model = "test"

    def tearDown(self):
        self.tmp.cleanup()

    def test_reminder_followup_changes_existing_reminder(self):
        b = self.brain
        b.process("Set a reminder to drink water in five minutes.", 1)
        advance(b.epoch)
        b.process("Actually, make that ten minutes.", 2)
        items = read_json(b.reminders.path, [])
        self.assertEqual(len(items), 1)
        self.assertIn("Updated the reminder", b.tts.messages[-1])

    def test_clear_history(self):
        b = self.brain
        b.history = [{"role": "user", "content": "old topic"}]
        with patch("epsilon.brain.ROOT", Path(self.tmp.name)):
            b.process("clear conversation", 1)
        self.assertEqual(b.history, [])

    def test_cancel_before_tool_dispatch(self):
        b = self.brain
        advance(b.epoch)
        with patch.object(b, "_try_execute_desktop_command") as dispatch:
            with self.assertRaises(Cancelled):
                b.process("open notepad", 1)
            dispatch.assert_not_called()

    def test_negative_confirmation_does_not_execute_pending_action(self):
        b = self.brain
        action = lambda: "deleted"
        action.__name__ = "delete_file"
        with patch.object(b, "_llm_try_dispatch_tool", return_value="Cancelled."):
            from unittest.mock import Mock
            guarded = Mock(wraps=action)
            guarded.__name__ = "delete_file"
            b.pending_confirmation = (time.monotonic()+30, guarded, (), {})
            b.process("yes but do not delete it", 1)
            guarded.assert_not_called()

    def test_http_wait_is_cancelled_before_first_token(self):
        b = self.brain
        started, released, cancelled = threading.Event(), threading.Event(), threading.Event()
        class Stream:
            async def __aenter__(self):
                started.set()
                try:
                    await asyncio.sleep(20)
                finally:
                    released.set()
            async def __aexit__(self, *args):
                pass
        class Client:
            def __init__(self, **kwargs):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            def stream(self, *args, **kwargs):
                return Stream()
        def consume():
            try:
                list(b._tokens([{"role": "user", "content": "hello"}]))
            except Cancelled:
                cancelled.set()
        with patch("httpx.AsyncClient", Client):
            thread = threading.Thread(target=consume)
            thread.start()
            self.assertTrue(started.wait(2))
            advance(b.epoch)
            self.assertTrue(cancelled.wait(1))
            self.assertTrue(released.wait(1))
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
