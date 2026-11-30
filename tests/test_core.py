import ast
import multiprocessing as mp
from pathlib import Path
import queue
import unittest
from epsilon.core import Settings, Segmenter, advance, current, check, Cancelled, is_sleep, is_stop, put_latest, begin_capture, finish_capture


class CoreTests(unittest.TestCase):
    def test_empty_recognition_resumes_instead_of_destroying_reply(self):
        ctx = mp.get_context("spawn")
        epoch, capture, paused = ctx.Value("i", 4), ctx.Value("i", 0), ctx.Event()
        candidate = begin_capture(capture, paused)
        self.assertTrue(paused.is_set())
        self.assertEqual(current(epoch), 4)
        finish_capture(capture, candidate, paused)
        self.assertFalse(paused.is_set())
        self.assertEqual(current(epoch), 4)

    def test_valid_recognition_commits_cancellation(self):
        ctx = mp.get_context("spawn")
        epoch, capture, paused = ctx.Value("i", 4), ctx.Value("i", 0), ctx.Event()
        candidate = begin_capture(capture, paused)
        self.assertEqual(finish_capture(capture, candidate, paused, epoch), 5)
        self.assertFalse(paused.is_set())

    def test_old_recognition_cannot_resume_during_new_speech(self):
        ctx = mp.get_context("spawn")
        capture, paused = ctx.Value("i", 0), ctx.Event()
        old = begin_capture(capture, paused)
        begin_capture(capture, paused)
        with self.assertRaises(Cancelled):
            finish_capture(capture, old, paused)
        self.assertTrue(paused.is_set())

    def test_interrupt_invalidates_existing_turn(self):
        epoch = mp.get_context("spawn").Value("i", 0)
        old = advance(epoch)
        check(epoch, old)
        advance(epoch)
        with self.assertRaises(Cancelled):
            check(epoch, old)

    def test_speech_onset_precedes_transcription_and_preserves_preroll(self):
        segment = Segmenter(Settings())
        for _ in range(8):
            self.assertEqual(segment.feed(b"a", False), (False, None))
        for _ in range(4):
            self.assertEqual(segment.feed(b"b", True), (False, None))
        onset, audio = segment.feed(b"b", True)
        self.assertTrue(onset)
        self.assertIsNone(audio)
        for _ in range(19):
            self.assertIsNone(segment.feed(b"c", False)[1])
        _, audio = segment.feed(b"c", False)
        self.assertTrue(audio.startswith(b"aaaaaaaabbbbb"))
        self.assertFalse(segment.active)

    def test_short_noise_does_not_interrupt(self):
        segment = Segmenter(Settings())
        for _ in range(10):
            self.assertFalse(segment.feed(b"x", True)[0])
            self.assertFalse(segment.feed(b"x", False)[0])

    def test_thinking_pause_does_not_split(self):
        segment = Segmenter(Settings())
        for _ in range(10):
            segment.feed(b"s", True)
        for _ in range(15):
            self.assertIsNone(segment.feed(b"p", False)[1])
        self.assertIsNone(segment.feed(b"s", True)[1])
        self.assertTrue(segment.active)

    def test_sleep_is_explicit_not_substring(self):
        self.assertTrue(is_sleep("Epsilon, go to sleep."))
        self.assertFalse(is_sleep("Explain why computers go to sleep"))
        self.assertTrue(is_stop("Stop talking!"))
        self.assertFalse(is_stop("Stop the music"))

    def test_bounded_queue_keeps_latest(self):
        q = queue.Queue(1)
        put_latest(q, "old")
        put_latest(q, "new")
        self.assertEqual(q.get_nowait(), "new")

    def test_ui_functions_unchanged(self):
        root = Path(__file__).resolve().parent.parent
        backup = root / "backups/main.before-overhaul.py"
        if not backup.is_file():
            self.skipTest("backups/main.before-overhaul.py not present in clean checkout")
        old = ast.parse(backup.read_text(encoding="utf-8"))
        new = ast.parse((root / "epsilon/ui.py").read_text(encoding="utf-8"))
        previous = {node.name: ast.dump(node) for node in old.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        for node in new.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                self.assertEqual(ast.dump(node), previous[node.name], node.name)


if __name__ == "__main__":
    unittest.main()
