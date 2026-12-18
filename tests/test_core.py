import multiprocessing as mp
import os
import queue
import tempfile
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

    def test_corner_orb_settings_and_geometry(self):
        import json
        from epsilon import ui
        from epsilon.hud_cards import HudCardManager, SCREEN_MARGIN

        cfg = Settings()
        self.assertEqual(cfg.orb_size, 30)
        self.assertEqual(cfg.orb_corner, "top_right")

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "cfg.json")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"orb_size": 24, "orb_corner": "bottom_left"}, fh)
            loaded = Settings.load(p)
            self.assertEqual(loaded.orb_size, 24)
            self.assertEqual(loaded.orb_corner, "bottom_left")

            for bad in ({"orb_size": 10}, {"orb_size": 200}, {"orb_corner": "bogus"}):
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump(bad, fh)
                with self.assertRaises(ValueError):
                    Settings.load(p)

        # Corner placement math across all 4 corners (win_size=90, orb_size=30, margin=14)
        tr = ui.corner_origin(1920, 1080, 90, 30, corner="top_right")
        tl = ui.corner_origin(1920, 1080, 90, 30, corner="top_left")
        br = ui.corner_origin(1920, 1080, 90, 30, corner="bottom_right")
        bl = ui.corner_origin(1920, 1080, 90, 30, corner="bottom_left")
        self.assertEqual(tr, (1920 - 14 - 15 - 45, 14 + 15 - 45))
        self.assertEqual(tl, (14 + 15 - 45, 14 + 15 - 45))
        self.assertGreater(br[0], bl[0])
        self.assertEqual(br[1], bl[1])
        self.assertGreater(br[1], tr[1])

        # HUD cards sharing a top corner clear the 30px orb cleanly when top_margin is supplied
        cleared_top = SCREEN_MARGIN + 30 + 18
        now = [0.0]
        mgr = HudCardManager(position="top_right", top_margin=cleared_top, clock=lambda: now[0])
        cid = mgr.push("timer", "Timer", "Tea")
        now[0] = 1.0  # past ENTER_SEC so the card settles to its visible slot
        mgr.tick(dt=0.05)
        card = mgr.find(cid)
        self.assertIsNotNone(card)
        self.assertEqual(card.phase, "visible")
        self.assertAlmostEqual(card.target_y, float(cleared_top), places=2)

    def test_corner_orb_state_and_headless_render(self):
        import math
        from epsilon import ui
        ui.set_state("listening")
        self.assertEqual(ui.get_state(), "listening")
        ui.hide_ui_overlay()
        self.assertTrue(ui.is_hidden)
        ui.show_ui_overlay()
        self.assertFalse(ui.is_hidden)

        # Dynamic mouse dodging: dodges immediately, keeps dodging when chased, returns home once clear
        motion = ui.HoverMotion()
        home = (1890.0, 30.0)
        bounds = (14.0, 14.0, 1906.0, 1032.0)
        dest1 = motion.target(home, home, (1885.0, 32.0), 21.0, bounds, 0.016)
        self.assertGreater(math.dist(dest1, (1885.0, 32.0)), 60.0)
        # Chasing the orb to dest1 forces an immediate second dodge (never lets mouse touch it)
        dest2 = motion.target(home, dest1, dest1, 21.0, bounds, 0.016)
        self.assertGreater(math.dist(dest2, dest1), 40.0)
        # Once the cursor moves far away for >1.25s, the orb returns to its home corner
        ret = dest2
        for _ in range(90):
            ret = motion.target(home, dest2, (200.0, 500.0), 21.0, bounds, 0.02)
        self.assertEqual(ret, home)

        step = ui.glide((0.0, 0.0), (100.0, 0.0), 0.1)
        fast_step = ui.glide((0.0, 0.0), (100.0, 0.0), 0.1, fast=True)
        self.assertGreater(fast_step[0], step[0])
        self.assertLess(fast_step[0], 100.0)

        prev_driver = os.environ.get("SDL_VIDEODRIVER")
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                shot = os.path.join(tmp, "orb.png")
                ui.set_state("idle")
                ui.run_ui(None, preview=True, seconds=0.05, capture=shot, orb_size=30, orb_corner="top_right")
                self.assertTrue(os.path.isfile(shot))
                from PIL import Image
                with Image.open(shot) as im:
                    self.assertEqual(im.size, (90, 90))
                    bbox = im.getbbox()
                    self.assertIsNotNone(bbox)
                    # Rendered 30px orb + centered ε should be symmetric around (45, 45)
                    cx = (bbox[0] + bbox[2]) / 2.0
                    cy = (bbox[1] + bbox[3]) / 2.0
                    self.assertAlmostEqual(cx, 45.0, delta=2.0)
                    self.assertAlmostEqual(cy, 45.0, delta=2.0)
        finally:
            if prev_driver is None:
                os.environ.pop("SDL_VIDEODRIVER", None)
            else:
                os.environ["SDL_VIDEODRIVER"] = prev_driver

    def test_dec15_log_fixes_routing_group_and_tts_chunks(self):
        from epsilon import audio_dsp, group
        from epsilon.brain import Brain, LOOK_RE, STREAM_CHUNK_MAX

        # 1. Mid-sentence screen look phrasings from Dec 12 epsilon.log hit LOOK_RE directly.
        for phrase in (
            "Okay, another question, take a look at my screen.",
            "Okay, I'll take a look at my screen again and tell me what's the answer for this one.",
            "Hey, can you check my screen and tell me what's wrong?",
        ):
            self.assertIsNotNone(LOOK_RE.search(phrase.lower()), phrase)
        for non_look in (
            "why did you look at my screen",
            "don't look at my screen",
            "check my screen brightness",
            "describe that repository from the screenshot",
        ):
            self.assertIsNone(LOOK_RE.search(non_look.lower()), non_look)

        # 2. Whisper "Groupode" mishearing toggles group mode immediately + prompt includes hint.
        self.assertEqual(group.parse_command("Enable Groupode."), ("group", True))
        self.assertEqual(group.parse_command("Disable Groupode"), ("group", False))
        self.assertIn("group mode", audio_dsp.WHISPER_PROMPT.lower())
        self.assertFalse(audio_dsp.is_hallucination("Enable group mode."))

        # 3. _speak_text keeps long single-sentence outputs within STREAM_CHUNK_MAX (120 chars).
        spoken = []
        fake = Brain.__new__(Brain)
        fake.tts = type("TTS", (), {"enqueue_sentence": staticmethod(spoken.append)})()
        long_sentence = (
            "This is a deliberately long screen description with several clauses, "
            "explaining the current multiple choice question on screen, and detailing the exact answer clearly."
        )
        fake._speak_text(long_sentence)
        self.assertGreaterEqual(len(spoken), 2)
        for chunk in spoken:
            self.assertLessEqual(len(chunk), STREAM_CHUNK_MAX)


if __name__ == "__main__":
    unittest.main()
