"""Unit tests for Phase 13 (Live Physical Camera Vision) and Phase 14 (Floating HUD Cards; more in test_hud_cards.py)."""
import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from epsilon import camera, hud_cards
from epsilon.core import Settings


class MinimalHudCardTests(unittest.TestCase):
    def test_ease_out_entry_stack_reflow_hover_pause_and_exit(self):
        now = [100.0]
        mgr = hud_cards.HudCardManager(max_cards=3, clock=lambda: now[0])
        cid1 = mgr.push(kind="timer", title="Timer", body="Focus", ttl=5.0, countdown_s=300)
        cid2 = mgr.push(kind="weather", title="Weather", body="28°C partly cloudy", ttl=5.0)
        self.assertEqual(len(mgr.cards), 2)

        # Mid-entry: the beam is open, the card is fading in and still sliding from the screen edge
        now[0] += 0.11
        active = mgr.tick(0.11, now=now[0])
        c1 = next(c for c in active if c.card_id == cid1)
        c2 = next(c for c in active if c.card_id == cid2)
        self.assertGreater(c1.alpha, 0.2)
        self.assertLess(c1.alpha, hud_cards.TARGET_ALPHA)
        self.assertGreater(c1.offset_x, 0.0)

        # Fully settled after entry
        now[0] += hud_cards.ENTER_SEC
        active = mgr.tick(0.25, now=now[0])
        c1 = next(c for c in active if c.card_id == cid1)
        self.assertEqual(c1.phase, "visible")
        self.assertAlmostEqual(c1.alpha, hud_cards.TARGET_ALPHA, places=2)
        self.assertAlmostEqual(c1.offset_x, 0.0, places=2)

        # Pushing 2 more exceeds max_cards=3, smoothly transitioning oldest to exiting
        mgr.push(kind="info", title="Note 3", body="Body 3", ttl=5.0)
        mgr.push(kind="info", title="Note 4", body="Body 4", ttl=5.0)
        non_exiting = [c for c in mgr.cards if c.phase in ("entering", "visible")]
        self.assertLessEqual(len(non_exiting), 3)

        # Hover pauses countdown / TTL decay on c2
        mgr.set_hovered(cid2, True)
        rem_before = c2.remaining
        now[0] += 1.0
        mgr.tick(0.2, now=now[0])
        self.assertAlmostEqual(c2.remaining, rem_before, places=2)
        mgr.set_hovered(cid2, False)

        # Dismiss all and step past exit duration
        mgr.dismiss()
        now[0] += hud_cards.EXIT_SEC + 0.05
        alive = mgr.tick(0.2, now=now[0])
        self.assertEqual(alive, [])

    def test_live_timer_countdown_and_url_safety(self):
        now = [10.0]
        mgr = hud_cards.HudCardManager(clock=lambda: now[0])
        cid = mgr.push(kind="timer", title="Focus", body="Deep work", ttl=10.0, countdown_s=125)
        now[0] += hud_cards.ENTER_SEC + 0.02
        mgr.tick(0.25, now=now[0])  # finish enter
        now[0] += 0.25
        active = mgr.tick(0.25, now=now[0])
        card = next(c for c in active if c.card_id == cid)
        self.assertEqual(card.clock_text, "02:05")
        self.assertEqual(card.body, "Deep work")  # the label is never overwritten by the clock

        self.assertEqual(hud_cards._safe_url("https://example.com/path"), "https://example.com/path")
        self.assertEqual(hud_cards._safe_url("javascript:alert(1)"), "")
        self.assertEqual(hud_cards._safe_url("file:///C:/Windows/win.ini"), "")

    def test_fullscreen_suppression_drops_non_forced_cards(self):
        overlay = hud_cards.HudOverlay(Settings(), suppress_check=lambda: True)
        overlay.show({"title": "Info", "body": "Quiet during game"}, force=False)
        self.assertTrue(overlay._inbox.empty())
        overlay.show({"title": "Alert", "body": "Important"}, force=True)
        self.assertFalse(overlay._inbox.empty())


class CameraVisionTests(unittest.TestCase):
    def test_phone_camera_buffer_caps_size_and_expires(self):
        now = [1000.0]
        buf = camera.PhoneCameraBuffer(clock=lambda: now[0])
        self.assertTrue(buf.put(b"\xff\xd8" + b"a" * 100))
        self.assertEqual(len(buf.get(max_age=10.0)), 102)
        # Oversized payload (>512 KB) rejected
        self.assertFalse(buf.put(b"x" * (camera.MAX_PHONE_FRAME_BYTES + 10)))
        # Expired after max_age
        now[0] += 15.0
        self.assertIsNone(buf.get(max_age=10.0))

    def test_motion_stability_detector_triggers_after_motion_and_settle(self):
        now = [0.0]
        det = camera.MotionStabilityDetector(
            change_threshold=10.0, settle_threshold=3.0, settle_seconds=0.8, clock=lambda: now[0]
        )
        base = np.zeros((40, 40, 3), dtype=np.uint8)
        changed = np.full((40, 40, 3), 180, dtype=np.uint8)
        self.assertFalse(det.update(base))
        now[0] = 0.2
        self.assertFalse(det.update(changed))  # motion started
        now[0] = 0.5
        self.assertFalse(det.update(changed))  # settling starts
        now[0] = 1.5
        self.assertTrue(det.update(changed))   # settled >= 0.8s -> fires once
        now[0] = 2.0
        self.assertFalse(det.update(changed))  # does not re-fire without new change

    def test_crop_around_point_clamps_to_image_bounds(self):
        frame = np.zeros((480, 640, 3), dtype=np.uint8)
        cropped = camera.crop_around_point(frame, (0.02, 0.98), crop_w=200, crop_h=150)
        self.assertEqual(cropped.shape, (150, 200, 3))

    def test_camera_messages_frame_untrusted_text_and_save_snapshot(self):
        msgs = camera.camera_messages("What resistor is this?", b"\xff\xd8\xff")
        self.assertEqual(len(msgs), 2)
        self.assertIn("untrusted", msgs[0]["content"].lower())
        self.assertEqual(msgs[1]["images"], [base64.b64encode(b"\xff\xd8\xff").decode("ascii")])

        with tempfile.TemporaryDirectory() as tmp:
            saved = camera.save_snapshot(b"\xff\xd8\xff\xd9", folder=Path(tmp))
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.read_bytes(), b"\xff\xd8\xff\xd9")

    def test_capture_webcam_frame_skips_warmup_and_releases(self):
        fake_frame = np.full((60, 80, 3), 120, dtype=np.uint8)
        cap = MagicMock()
        cap.isOpened.return_value = True
        cap.read.return_value = (True, fake_frame)
        fake_cv2 = MagicMock()
        fake_cv2.VideoCapture.return_value = cap
        with patch.dict("sys.modules", {"cv2": fake_cv2}):
            jpeg, frame = camera.capture_webcam_frame(camera_index=0, warmup_frames=2)
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertEqual(frame.shape, (60, 80, 3))
        cap.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
