from collections import defaultdict
import multiprocessing as mp
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import numpy as np
from epsilon.core import Settings, advance, Cancelled
from epsilon import speech as speech_mod
from epsilon.speech import Speech


class SpeechTests(unittest.TestCase):
    def bare_speech(self):
        speech = Speech.__new__(Speech)
        speech.config = Settings()
        speech.epoch = mp.get_context("spawn").Value("i", 1)
        speech.emit = lambda *args: None
        speech.text = queue.Queue(2)
        speech.audio = queue.Queue(3)
        speech.local = threading.local()
        speech.lock = threading.Lock()
        speech.pending = defaultdict(int)
        speech.delivered = defaultdict(list)
        speech.partial = {}
        speech.closed = threading.Event()
        return speech

    def test_cancelled_producer_cannot_enqueue_or_reset_cancellation(self):
        speech = self.bare_speech()
        speech.bind(1)
        advance(speech.epoch)
        with self.assertRaises(Cancelled):
            speech.enqueue_sentence("Old response must never resume")
        self.assertTrue(speech.text.empty())
        speech.bind(2)
        speech.enqueue_sentence("New response")
        self.assertEqual(speech.text.get_nowait(), (2, "New response"))

    def test_long_reports_are_chunked_without_losing_words(self):
        speech = self.bare_speech()
        speech.text = queue.Queue()
        text = "A long memory report with many words " * 80
        speech.enqueue_sentence(text, 1)
        chunks = []
        while not speech.text.empty():
            turn, chunk = speech.text.get_nowait()
            self.assertEqual(turn, 1)
            self.assertLessEqual(len(chunk), 320)
            chunks.append(chunk)
        self.assertEqual(" ".join(chunks).split(), text.split())
        self.assertEqual(speech.pending[1], len(chunks))

    def test_cancellation_releases_backpressured_producer(self):
        speech = self.bare_speech()
        q = queue.Queue(1)
        q.put("full")
        cancelled = threading.Event()
        def producer():
            try:
                speech._put(q, "old", 1)
            except Cancelled:
                cancelled.set()
        thread = threading.Thread(target=producer)
        thread.start()
        advance(speech.epoch)
        self.assertTrue(cancelled.wait(0.5))
        thread.join()
        self.assertEqual(q.get(), "full")

    def test_history_omits_unplayed_text(self):
        speech = self.bare_speech()
        speech.delivered[1] = ["First sentence."]
        speech.partial[1] = "Secret unplayed remainder."
        heard = speech.heard(1)
        self.assertIn("First sentence.", heard)
        self.assertIn("Interrupted", heard)
        self.assertNotIn("Secret", heard)

    def test_pocket_missing_clip_raises_clear_error(self):
        fake_model = MagicMock(has_voice_cloning=True, sample_rate=24000)
        cfg = Settings(tts_backend="pocket", pocket_voice="models/voices/does_not_exist_12345.wav")
        with patch("pocket_tts.TTSModel.load_model", return_value=fake_model):
            with self.assertRaises(FileNotFoundError):
                speech_mod._load_pocket(cfg)

    def test_pocket_requires_voice_cloning_weights_for_wav(self):
        fake_model = MagicMock(has_voice_cloning=False, sample_rate=24000)
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "jarvis.wav"
            clip.write_bytes(b"RIFF")
            cfg = Settings(tts_backend="pocket", pocket_voice=str(clip))
            with patch("pocket_tts.TTSModel.load_model", return_value=fake_model):
                with self.assertRaises(PermissionError):
                    speech_mod._load_pocket(cfg)

    def test_synth_sets_stop_event_when_turn_cancelled(self):
        speech = self.bare_speech()
        stop_seen = threading.Event()

        def fake_synth(text, stop=None):
            yield np.zeros(480, dtype=np.float32)
            advance(speech.epoch)
            yield np.zeros(480, dtype=np.float32)
            if stop is not None and stop.is_set():
                stop_seen.set()

        speech.synthesize = fake_synth
        speech.bind(1)
        speech.enqueue_sentence("Interrupt me")
        worker = threading.Thread(target=speech._synth, daemon=True)
        worker.start()
        time.sleep(0.15)
        speech.closed.set()
        worker.join(timeout=1)
        self.assertFalse(speech.busy(1))
        # Second chunk should not be queued after epoch advanced
        items = []
        while not speech.audio.empty():
            items.append(speech.audio.get_nowait())
        self.assertEqual(len(items), 1)
