"""Unit tests for Skydive-style local Computer Use (ScreenObserver, ScreenAnnotator, fast GUI loop)
and Dec 15 live-log fixes."""
import json
import multiprocessing as mp
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from epsilon import annotator, desktop
from epsilon.actions import WindowsEnvironment
from epsilon.agent import DOMAINS, SemanticAgent
from epsilon.brain import Brain, STREAM_CHUNK_MAX
from epsilon.core import Cancelled, Settings, is_sleep
from epsilon.group import Room
from epsilon.screen_observer import FrameSnapshot, ScreenObserver, UIElement, compute_grid, frame_diff, match_elements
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
    b.screen_observer = None
    return b


class ScreenObserverTests(unittest.TestCase):
    def test_frame_grid_diff_detects_change(self):
        im_a = Image.new("RGB", (64, 64), (20, 20, 20))
        im_b = Image.new("RGB", (64, 64), (20, 20, 20))
        im_c = Image.new("RGB", (64, 64), (220, 220, 220))
        ga, gb, gc = compute_grid(im_a), compute_grid(im_b), compute_grid(im_c)
        self.assertEqual(frame_diff(ga, gb), 0.0)
        self.assertGreater(frame_diff(ga, gc), 0.7)

    def test_match_elements_handles_names_ordinals_and_youtube_thumbnails(self):
        elements = [
            UIElement("1", "Home", "HyperlinkControl", (10, 80, 90, 110), (50, 95), hwnd=10),
            UIElement("2", "Shorts", "HyperlinkControl", (10, 120, 90, 150), (50, 135), hwnd=10),
            UIElement("3", "Search", "EditControl", (300, 30, 800, 68), (550, 49), editable=True, hwnd=10),
            UIElement("4", "Export Video", "ButtonControl", (1050, 40, 1180, 76), (1115, 58), hwnd=10),
            UIElement("5", "Building a Local Voice AI in Python", "HyperlinkControl", (180, 220, 520, 420), (350, 320), hwnd=10),
            UIElement("6", "Acoustic Guitar Fingerpicking Tutorial", "HyperlinkControl", (560, 220, 900, 420), (730, 320), hwnd=10),
        ]
        # Exact/named button
        top_export = match_elements("export button", elements)
        self.assertEqual(top_export[0][1].name, "Export Video")

        # Search input
        top_search = match_elements("search bar", elements)
        self.assertEqual(top_search[0][1].name, "Search")

        # Generic YouTube video thumbnail query skips "Home"/"Shorts" chrome noise and picks real videos
        vids = match_elements("a video thumbnail", elements)
        self.assertTrue(vids)
        self.assertNotIn(vids[0][1].name, ("Home", "Shorts"))
        self.assertIn("Building a Local Voice AI", vids[0][1].name)

        # Ordinal "second video" selects the second video left-to-right
        second = match_elements("second video", elements)
        self.assertEqual(second[0][1].name, "Acoustic Guitar Fingerpicking Tutorial")

    def test_wait_for_change_returns_early_and_respects_cancellation(self):
        obs = ScreenObserver()
        before = (10,) * 256
        frames = iter([(10,) * 256, (180,) * 256])
        with patch.object(obs, "capture_grid", side_effect=lambda **kw: next(frames)):
            changed, diff = obs.wait_for_change(before, timeout=0.8, poll_s=0.01)
        self.assertTrue(changed)
        self.assertGreater(diff, 0.5)

        def abort():
            raise Cancelled()

        with self.assertRaises(Cancelled):
            obs.wait_for_change(before, timeout=0.5, poll_s=0.01, checkpoint=abort)

    def test_fresh_jpeg_b64_uses_ram_frame_and_expires_when_stale(self):
        obs = ScreenObserver()
        img = Image.new("RGB", (320, 200), (40, 80, 120))
        snap = FrameSnapshot(
            timestamp=time.monotonic(), hwnd=42, title="Demo",
            region={"left": 0, "top": 0, "width": 320, "height": 200},
            grid=compute_grid(img), image=img,
        )
        obs.update_snapshot(42, [], frame=snap)
        res = obs.fresh_jpeg_b64(hwnd=42, max_width=200, max_age=1.0)
        self.assertIsNotNone(res)
        self.assertTrue(len(res[0]) > 50)
        self.assertIsNone(obs.fresh_jpeg_b64(hwnd=999, max_age=1.0))
        snap.timestamp -= 5.0
        self.assertIsNone(obs.fresh_jpeg_b64(hwnd=42, max_age=0.45))


class AnnotatorTests(unittest.TestCase):
    def test_manager_lifecycle_and_headless_rendering(self):
        now = [100.0]
        mgr = annotator.AnnotationManager(clock=lambda: now[0], max_items=3)
        aid = mgr.add({"kind": "box", "box": (300, 200, 500, 280), "label": "Click · Export", "duration_s": 2.0})
        self.assertIsNotNone(aid)
        rid = mgr.add({"kind": "ripple", "point": (-200, 150), "color": "amber", "duration_s": 0.5})
        pid = mgr.add({"kind": "point", "point": (600, 400), "label": "Settings", "color": "cyan", "duration_s": 4.0})

        live, expired = mgr.active(now[0] + 0.2)
        self.assertEqual(len(live), 3)
        self.assertEqual(expired, [])
        for ann in live:
            im, x, y = annotator.render_annotation(ann, now[0] + 0.2)
            self.assertEqual(im.mode, "RGBA")
            self.assertIsNotNone(im.getbbox(), f"{ann.kind} rendered pixels")
            if ann.ann_id == rid:
                self.assertLess(x, 0, "negative multi-monitor coordinates preserved")

        now[0] = 100.7
        live2, expired2 = mgr.active()
        self.assertIn(rid, expired2)
        self.assertEqual(len(live2), 2)
        self.assertEqual(set(mgr.clear()), {aid, pid})


class FastGuiLoopAndLogFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = make_brain(self.tmp.name)
        self.agent = SemanticAgent(self.brain)
        self.agent.path = Path(self.tmp.name) / "task.json"
        self.agent.state = {}
        self.env = WindowsEnvironment(self.brain)
        self.env.agent = self.agent
        self.env.hwnd = 77

    def tearDown(self):
        self.tmp.cleanup()

    def test_live_observer_powers_instant_click_highlight_and_inspect(self):
        obs = ScreenObserver()
        elems = [
            UIElement("1", "Export", "ButtonControl", (800, 120, 920, 160), (860, 140), hwnd=77),
            UIElement("2", "Cool Science Documentary Ep 1", "HyperlinkControl", (200, 260, 560, 460), (380, 360), hwnd=77),
        ]
        obs.update_snapshot(77, elems)
        self.brain.screen_observer = obs

        # 1. inspect_window returns cached elements (<5 ms, no live UIA walk)
        with patch.object(self.env, "focus"), \
                patch.object(self.env, "window", return_value={"app": "app.exe", "title": "Studio", "hwnd": 77}):
            insp = self.env.inspect_window()
        self.assertTrue(insp.ok)
        self.assertEqual(insp.data.get("source"), "live_observer")
        self.assertEqual(len(insp.data["controls"]), 2)

        # 2. click_on_screen hits live UIA without touching vision LLM, emits box + ripple annotations
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(self.env, "window", return_value={"app": "app.exe", "title": "Studio", "hwnd": 77}), \
                patch.object(desktop.pyautogui, "click") as click_mock, \
                patch.object(obs, "capture_grid", return_value=(10,) * 256), \
                patch.object(obs, "wait_for_change", return_value=(True, 0.14)), \
                patch.object(self.brain, "_tokens") as vlm:
            res = self.env.click_on_screen("Export")
        self.assertTrue(res.ok and res.verified)
        self.assertEqual(res.data["source"], "live_uia")
        click_mock.assert_called_once_with(860, 140)
        vlm.assert_not_called()
        ann_kinds = [c.args[2]["kind"] for c in self.brain.emit.call_args_list if c.args[0] == "annotate"]
        self.assertIn("box", ann_kinds)
        self.assertIn("ripple", ann_kinds)

        # 3. highlight_on_screen draws reticle without clicking
        self.brain.emit.reset_mock()
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(desktop.pyautogui, "click") as click_mock:
            hl = self.env.highlight_on_screen("Export")
        self.assertTrue(hl.ok)
        click_mock.assert_not_called()
        ann_kinds = [c.args[2]["kind"] for c in self.brain.emit.call_args_list if c.args[0] == "annotate"]
        self.assertIn("box", ann_kinds)
        self.assertIn("highlight_on_screen", DOMAINS["interface"])
        self.assertIn("highlight_on_screen", DOMAINS["vision"])

    def test_gui_quick_fast_clicks_safe_targets_and_blocks_sensitive_or_guest(self):
        obs = ScreenObserver()
        obs.update_snapshot(77, [
            UIElement("1", "Export", "ButtonControl", (800, 120, 920, 160), (860, 140), hwnd=77),
            UIElement("2", "Delete Account", "ButtonControl", (800, 200, 920, 240), (860, 220), hwnd=77),
        ])
        self.brain.screen_observer = obs
        self.brain.agent = self.agent
        self.agent.environment = self.env

        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(self.env, "click_on_screen", return_value=Mock(message="Clicked Export.")) as clk:
            self.assertTrue(self.brain._quick("Click Export", 1, 0.0))
            clk.assert_called_once_with("export", action="click")

            # Sensitive/destructive targets never fast-click
            clk.reset_mock()
            self.assertFalse(self.brain._quick("Click Delete Account", 1, 0.0))
            clk.assert_not_called()

            # Guests never fast-click
            self.brain.speaker = "guest"
            self.assertFalse(self.brain._quick("Click Export", 1, 0.0))
            clk.assert_not_called()

        # World geography question is NOT hijacked by highlight fast-path
        self.brain.speaker = "owner"
        with patch.object(self.env, "highlight_on_screen") as hl:
            self.assertFalse(self.brain._quick("Show me where Tokyo is", 1, 0.0))
            hl.assert_not_called()

    def test_dec15_log_fixes_confirm_media_sleep_and_point_match(self):
        # Fix 1: Non-destructive click_on_screen allows inherited owner; destructive delete_file still demands fresh owner
        safe_click = Mock(__name__="click_on_screen", return_value="Clicked video.")
        safe_click._non_destructive = True
        self.brain.speaker = "owner"
        self.brain.speaker_fresh = False
        self.brain.pending_confirmation = (time.monotonic() + 30, safe_click, (), {})
        self.assertTrue(self.brain._confirmation("Confirm.", 1))
        safe_click.assert_called_once()

        destructive = Mock(__name__="delete_file", return_value="Deleted.")
        self.brain.tts.messages.clear()
        self.brain.pending_confirmation = (time.monotonic() + 30, destructive, (), {})
        self.assertTrue(self.brain._confirmation("Confirm.", 1))
        destructive.assert_not_called()
        self.assertIn("yes, confirm that now", self.brain.tts.messages[-1].lower())

        # Fix 2: Dec 15 media fast-paths ("Post the music for it now", "No, um, stop the music for now") + JSON leak sanitization
        with patch.object(desktop, "control_media", return_value="The active player is paused.") as media:
            self.assertTrue(self.brain._quick("Post the music for it now.", 1, 0.0))
            media.assert_called_with("pause")
            media.reset_mock()
            self.assertTrue(self.brain._quick("No, um, stop the music for now.", 1, 0.0))
            media.assert_called_with("pause")

        with patch("epsilon.desktop._media_session_action", return_value="The active player is paused.") as ms:
            async def fake_action(act, app):
                return f"{act}:{app}"
            ms.side_effect = fake_action
            out = desktop.control_media("pause}}`user{", "notepad")
            self.assertEqual(out, "pause:notepad")

        # Fix 4: "That is fine. Stand by for now." enters standby cleanly
        self.assertTrue(is_sleep("That is fine. Stand by for now."))
        self.assertFalse(is_sleep("Explain why computers go to sleep"))

        # Fix 5: Shorter Pocket-TTS chunk cap (96 chars)
        self.assertEqual(STREAM_CHUNK_MAX, 96)
        self.brain.tts.messages.clear()
        self.brain._speak_text(
            "This is a long spoken reply with several detailed clauses that previously stalled Pocket-TTS on CPU for many seconds."
        )
        self.assertGreaterEqual(len(self.brain.tts.messages), 2)
        for chunk in self.brain.tts.messages:
            self.assertLessEqual(len(chunk), STREAM_CHUNK_MAX)

        # Turn 58 VLM verification fix: YouTube thumbnail hyperlink named after video title verifies True
        fake_ctrl = Mock(Name="My Favorite Anime Opening Explained", ControlTypeName="HyperlinkControl")
        fake_auto = Mock()
        fake_auto.UIAutomationInitializerInThread.return_value.__enter__ = Mock(return_value=None)
        fake_auto.UIAutomationInitializerInThread.return_value.__exit__ = Mock(return_value=False)
        fake_auto.ControlFromPoint.return_value = fake_ctrl
        with patch.dict("sys.modules", {"uiautomation": fake_auto}):
            self.assertTrue(WindowsEnvironment._point_matches((400, 350), "a video thumbnail", ""))

    def test_new_computer_use_settings_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "cfg.json")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"live_screen_observer": True, "screen_observer_hz": 3.0,
                           "screen_annotations_enabled": True, "grounding_max_width": 960}, fh)
            cfg = Settings.load(p)
            self.assertEqual(cfg.screen_observer_hz, 3.0)
            self.assertEqual(cfg.grounding_max_width, 960)
            for bad in ({"screen_observer_hz": 0.1}, {"screen_observer_hz": 20.0}, {"grounding_max_width": 200}):
                with open(p, "w", encoding="utf-8") as fh:
                    json.dump(bad, fh)
                with self.assertRaises(ValueError):
                    Settings.load(p)

    def test_universal_contextual_sidebar_and_relative_steering(self):
        from epsilon.screen_observer import find_relative_element, parse_relative_direction

        # 1. Contextual "play button on Rap God" matches Spotify row button directly or by row proximity
        spotify_elems = [
            UIElement("1", "Rap God", "TextControl", (260, 300, 480, 332), (370, 316), hwnd=88),
            UIElement("2", "Play", "ButtonControl", (210, 302, 244, 330), (227, 316), hwnd=88),
            UIElement("3", "Lose Yourself", "TextControl", (260, 360, 480, 392), (370, 376), hwnd=88),
            UIElement("4", "Play", "ButtonControl", (210, 362, 244, 390), (227, 376), hwnd=88),
        ]
        hits = match_elements("the play button on Rap God", spotify_elems)
        self.assertTrue(hits)
        self.assertEqual(hits[0][1].center, (227, 316))

        # 2. Verbose planner instruction ("Click one of the recommended videos in the YouTube sidebar")
        yt_elems = [
            UIElement("1", "New", "TextControl", (1300, 200, 1340, 220), (1320, 210), hwnd=88),
            UIElement("2", "Main Player Video Title Here", "HyperlinkControl", (100, 200, 900, 600), (500, 400), hwnd=88),
            UIElement("3", "Sidebar Video Alpha Deep Dive", "HyperlinkControl", (1250, 240, 1750, 340), (1500, 290), hwnd=88),
            UIElement("4", "Sidebar Video Beta Breakdown", "HyperlinkControl", (1250, 360, 1750, 460), (1500, 410), hwnd=88),
        ]
        sb_hits = match_elements(
            "Click one of the recommended videos in the YouTube sidebar",
            yt_elems,
            window_rect=(0, 0, 1920, 1080),
        )
        self.assertTrue(sb_hits)
        self.assertEqual(sb_hits[0][1].name, "Sidebar Video Alpha Deep Dive")

        # 3. Relative steering ("the video below it") picks Sidebar Video Beta
        self.assertEqual(parse_relative_direction("point to the video below it"), "below")
        rel = find_relative_element("below", sb_hits[0][1].rect, yt_elems, "the video below it")
        self.assertIsNotNone(rel)
        self.assertEqual(rel.name, "Sidebar Video Beta Breakdown")

    def test_universal_mouse_type_drag_and_multi_step_gui_task(self):
        from epsilon.actions import guest_blocked
        self.assertTrue({"type_text", "drag_on_screen", "run_gui_task"} <= guest_blocked())

        obs = ScreenObserver()
        obs.update_snapshot(77, [
            UIElement("1", "Clip 1", "ListItemControl", (100, 500, 240, 560), (170, 530), hwnd=77),
            UIElement("2", "Track 2", "ListItemControl", (400, 500, 600, 560), (500, 530), hwnd=77),
        ])
        self.brain.screen_observer = obs

        # 1. Double-click / right-click / hover support
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(self.env, "window", return_value={"app": "premiere.exe", "title": "Edit", "hwnd": 77}), \
                patch.object(obs, "capture_grid", return_value=(10,) * 256), \
                patch.object(obs, "wait_for_change", return_value=(True, 0.08)), \
                patch.object(desktop.pyautogui, "doubleClick") as dbl, \
                patch.object(desktop.pyautogui, "rightClick") as rclk:
            r1 = self.env.click_on_screen("Clip 1", action="double_click")
            r2 = self.env.click_on_screen("Clip 1", action="right_click")
        self.assertTrue(r1.ok and r2.ok)
        dbl.assert_called_once_with(170, 530)
        rclk.assert_called_once_with(170, 530)

        # 2. Universal drag_on_screen
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(obs, "capture_grid", return_value=(10,) * 256), \
                patch.object(obs, "wait_for_change", return_value=(True, 0.2)), \
                patch.object(desktop.pyautogui, "moveTo") as mv, \
                patch.object(desktop.pyautogui, "dragTo") as drg:
            dr = self.env.drag_on_screen("Clip 1", "Track 2")
        self.assertTrue(dr.ok)
        mv.assert_called_once_with(170, 530, duration=0.12)
        drg.assert_called_once_with(500, 530, duration=0.35, button="left")

        # 3. Universal type_text (works on ANY focused app, preserves clipboard)
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch.object(obs, "capture_grid", return_value=(10,) * 256), \
                patch.object(obs, "wait_for_change", return_value=(True, 0.05)), \
                patch.object(desktop, "paste_into_focused") as paste, \
                patch.object(desktop.pyautogui, "press") as press, \
                patch("pyperclip.paste", side_effect=["old clip", "Rap God"]), \
                patch("pyperclip.copy") as clip_copy:
            tr = self.env.type_text("Rap God", press_enter=True)
        self.assertTrue(tr.ok)
        paste.assert_called_once_with("Rap God")
        press.assert_called_once_with("enter")
        clip_copy.assert_called_with("old clip")

        # 4. Multi-step universal run_gui_task legacy JSON fallback (click -> done)
        self.brain.config.gui_streaming_vlm = False
        steps = iter([
            json.dumps({"thought": "Click play on Rap God", "action": "click", "bbox_2d": [200, 300, 260, 360], "label": "Play Rap God"}),
            json.dumps({"thought": "Playback started", "action": "done", "summary": "Started playing Rap God."}),
        ])
        with patch.object(desktop, "_get_target_app_window", return_value=77), \
                patch("epsilon.vision.capture", return_value=("img", {"left": 0, "top": 0, "width": 1000, "height": 1000})), \
                patch.object(self.brain, "_tokens", side_effect=lambda *a, **k: iter([next(steps)])), \
                patch.object(obs, "capture_grid", return_value=(10,) * 256), \
                patch.object(obs, "wait_for_change", return_value=(True, 0.12)), \
                patch.object(desktop.pyautogui, "click") as clk:
            gt = self.env.run_gui_task("Click play on Rap God", max_steps=4)
        self.brain.config.gui_streaming_vlm = True
        self.assertTrue(gt.ok)
        self.assertIn("Rap God", gt.message)
        clk.assert_called_once_with(230, 330)

        # 5. Opaque/Electron VLM verification trusts confident matching non-sensitive VLM label when UIA is empty
        fake_auto = Mock()
        fake_auto.UIAutomationInitializerInThread.return_value.__enter__ = Mock(return_value=None)
        fake_auto.UIAutomationInitializerInThread.return_value.__exit__ = Mock(return_value=False)
        fake_auto.ControlFromPoint.return_value = Mock(Name="", ControlTypeName="PaneControl")
        with patch.dict("sys.modules", {"uiautomation": fake_auto}):
            self.assertTrue(WindowsEnvironment._point_matches((230, 330), "play button on Rap God", "Play Rap God", allow_opaque_vlm=True))
            self.assertFalse(WindowsEnvironment._point_matches((230, 330), "a video", "New", allow_opaque_vlm=True))

    def test_dec15_evening_log_fixes_look_click_scroll_minimize_video_and_title_guard(self):
        self.brain.agent = self.agent
        self.agent.environment = self.env

        # Turn 26: Look-and-click MUST NOT be hijacked by read-only _look(); resolves "on it" -> "on Rap God"!
        with patch.object(self.brain, "_look") as look, \
                patch.object(self.env, "click_on_screen", return_value=Mock(message="Clicked Play Rap God.")) as clk:
            handled = self.brain._quick(
                "You know, take a look at my screen and there is a song called Rap God and I want you to click the play button on it.",
                1, 0.0,
            )
        self.assertTrue(handled)
        look.assert_not_called()
        clk.assert_called_once_with("play button on Rap God", action="click")

        # Turn 3: "Let's minimize this current window." -> instant minimize_window
        with patch.object(desktop, "minimize_window", return_value="Minimized window.") as mini:
            self.assertTrue(self.brain._quick("Let's minimize this current window.", 1, 0.0))
        mini.assert_called_once()

        # Turn 9: "Okay, pause the video for now." -> instant control_media("pause")
        with patch.object(desktop, "control_media", return_value="The active player is paused.") as media:
            self.assertTrue(self.brain._quick("Okay, pause the video for now.", 1, 0.0))
        media.assert_called_once_with("pause")

        # Turns 10 & 11: "Let's scroll a little bit." / "Scroll further." -> instant scroll_page
        with patch.object(desktop, "scroll_page", return_value="Scrolled down.") as scr:
            self.assertTrue(self.brain._quick("Let's scroll a little bit.", 1, 0.0))
            scr.assert_called_with("down", "little")
            self.assertTrue(self.brain._quick("Scroll further.", 1, 0.0))
            scr.assert_called_with("down", "medium")

        # Turn 16 & universal shortcuts: "Add a new tab", "Undo", "Press enter"
        with patch.object(self.env, "browser_new_tab", return_value=Mock(message="Opened a new tab.")) as nt, \
                patch.object(desktop, "press_key", return_value="Pressed.") as pk:
            self.assertTrue(self.brain._quick("Add a new tab", 1, 0.0))
            nt.assert_called_once_with("current")
            self.assertTrue(self.brain._quick("Undo", 1, 0.0))
            pk.assert_called_with("ctrl+z")
            self.assertTrue(self.brain._quick("Press enter", 1, 0.0))
            pk.assert_called_with("enter")

        # Turn 5: click_control refuses clicking window chrome "Minimize" when goal wasn't minimizing
        self.agent.state["last_goal"] = "Click the YouTube video"
        fake_min = Mock(Name="Minimize", ControlTypeName="ButtonControl", IsOffscreen=False, IsEnabled=True)
        self.env.controls = {"2": fake_min}
        self.env.control_time = time.monotonic()
        with patch.object(self.env, "focus"):
            res = self.env.click_control("2")
        self.assertFalse(res.ok)
        fake_min.Click.assert_not_called()

        # Turn 2: _title_guard allows lowercase quoted example voice commands while blocking unverified titles
        guard = self.brain._title_guard([{"role": "user", "content": "Introduce yourself."}])
        self.assertTrue(guard('You can say things like "show me the weather" or "set a reminder".'))
        self.assertFalse(guard('You should listen to "Koi no Uta" right now.'))

    def test_dec15_1800_log_fixes_calculator_spotify_search_close_and_standby(self):
        self.brain.agent = self.agent
        self.agent.environment = self.env

        # Bug 1a: _find_app_window("Calculator") ignores empty-title zombie ApplicationFrameWindow
        fake_win32gui = Mock()
        fake_win32gui.IsWindowVisible.return_value = True
        fake_win32gui.IsIconic.return_value = False
        fake_win32gui.GetWindowRect.return_value = (0, 0, 800, 600)
        fake_win32gui.GetClassName.side_effect = lambda h: "ApplicationFrameWindow"
        fake_win32gui.GetWindowText.side_effect = lambda h: "" if h == 101 else "Settings"
        def fake_enum(cb, _):
            cb(101, None)
            cb(102, None)
        fake_win32gui.EnumWindows.side_effect = fake_enum
        fake_win32proc = Mock()
        fake_win32proc.GetWindowThreadProcessId.return_value = (0, 0)
        with patch.dict("sys.modules", {"win32gui": fake_win32gui, "win32process": fake_win32proc}):
            hwnd, title = desktop._find_app_window("Calculator")
        self.assertIsNone(hwnd, "must not match empty zombie ApplicationFrameWindow or Settings")

        # Bug 1b: actions.calculate() recognizes Windows 11 UWP Calculator by title under ApplicationFrameHost.exe
        with patch.object(self.env, "window", return_value={"app": "ApplicationFrameHost.exe", "title": "Calculator", "hwnd": 77}), \
                patch.object(self.env, "focus"), \
                patch.object(self.env, "inspect_window", return_value=Mock(data={})), \
                patch.object(desktop.pyautogui, "press") as press, \
                patch.object(desktop.pyautogui, "write") as write, \
                patch("time.sleep"):
            calc_res = self.env.calculate("5 * 2")
        self.assertTrue(calc_res.ok)
        write.assert_called_once_with("5 * 2", interval=0.04)
        self.assertIn("10", calc_res.message)
        self.assertTrue(any(c.args == ("enter",) for c in press.call_args_list))

        # Bug 2: All Dec 15 Spotify search & play phrasings route cleanly (incl. M&M's -> Eminem)
        with patch.object(desktop, "search_on_spotify", return_value="Searched Spotify.") as sp_search, \
                patch.object(desktop, "play_on_spotify", return_value="Playing.") as sp_play:
            self.assertTrue(self.brain._quick("Okay, here in Spotify, I want you to search about M&M's Godzilla.", 1, 0.0))
            sp_search.assert_called_with("Eminem Godzilla")
            self.assertTrue(self.brain._quick("And search about Godzilla here in Spotify.", 1, 0.0))
            sp_search.assert_called_with("Godzilla")
            self.assertTrue(self.brain._quick("No, the Godzilla, I want you to search it on Spotify.", 1, 0.0))
            sp_search.assert_called_with("Godzilla")
            self.assertTrue(self.brain._quick("Not brother search, go and have it on inside Spotify, search Godzilla.", 1, 0.0))
            sp_search.assert_called_with("Godzilla")
            self.assertTrue(self.brain._quick("In Spotify, I want you to search M&M's Rap God and play that as a music.", 1, 0.0))
            sp_play.assert_called_with("Eminem Rap God")

        # Bug 3 & 4: Leading "And stop the music." and Whisper "I'm close this setting window."
        with patch.object(desktop, "control_media", return_value="Spotify is paused.") as media, \
                patch.object(desktop, "close_application", return_value="Closed Settings.") as closer:
            self.assertTrue(self.brain._quick("And stop the music.", 1, 0.0))
            media.assert_called_with("pause")
            self.assertTrue(self.brain._quick("I'm close this setting window.", 1, 0.0))
            closer.assert_called_with("settings")

        # Bug 5: Trailing standalone "Stand by." after a sentence enters standby cleanly without false positives
        self.assertTrue(is_sleep("Okay, you're not understanding this. Stand by."))
        self.assertFalse(is_sleep("Explain why computers go to sleep"))
        self.assertFalse(is_sleep("Don't go to sleep."))
        self.assertFalse(is_sleep("Why did you stand by?"))

    def test_dec15_evening_live_log_regressions(self):
        """Regression guard for all 5 root causes observed in the 2026-12-15 18:16-18:19 live test."""
        from epsilon import audio_dsp

        # 1. Headphones-mode self-echo must NOT drop verified owner speech or long (>2.2s) utterances
        reply = "Switched to Spotify Free. Maximized Spotify Free. I want you to search Spotify."
        self.assertEqual(
            audio_dsp.self_echo_verdict(
                "I want you to search Spotify for Rap God",
                reply,
                echo_risk=False,
                require_name=False,
                verified_owner=True,
                duration_ms=4500,
            ),
            "accept",
        )
        # Long unverified speech in headphones mode (playback was paused at onset) is also accepted
        self.assertEqual(
            audio_dsp.self_echo_verdict(
                "I want you to search Spotify for Rap God",
                reply,
                echo_risk=False,
                require_name=False,
                verified_owner=False,
                duration_ms=4500,
            ),
            "accept",
        )
        # Short verbatim unverified headphone bleed is still dropped
        self.assertEqual(
            audio_dsp.self_echo_verdict(
                "Switched to Spotify Free",
                reply,
                echo_risk=False,
                require_name=False,
                verified_owner=False,
                duration_ms=900,
            ),
            "echo",
        )

        # 2. Spotify UI search uses live Ctrl+L + clipboard-preserving paste instead of ignored spotify:search: URI,
        #    and Whisper's "search and spotify your rap god" hits the instant Spotify fast-path
        with patch.object(desktop, "search_on_spotify", return_value="Searched Spotify for rap god.") as sp_search:
            self.assertTrue(self.brain._quick(
                "Are you listening? I want you to search and spotify your rap god.", 1, 0.0))
            sp_search.assert_called_once_with("rap god")

        with patch.object(desktop, "_ensure_spotify_window", return_value=(777, True)), \
                patch.object(desktop, "_force_foreground_window", return_value=True), \
                patch.object(desktop, "_get_target_app_window", return_value=777), \
                patch.object(desktop, "paste_into_focused") as paste, \
                patch.object(desktop.pyautogui, "hotkey") as hotkey, \
                patch.object(desktop.pyautogui, "press") as press, \
                patch("win32gui.GetWindowRect", return_value=(0, 0, 1920, 1080)), \
                patch("pyperclip.paste", side_effect=["saved_clip", "Rap God"]), \
                patch("pyperclip.copy") as clip_copy, \
                patch("os.startfile") as startfile, \
                patch("time.sleep"):
            # Force fallback path when UIA raises (or CEF window has no EditControl exposed)
            with patch.dict("sys.modules", {"uiautomation": None}):
                msg = desktop.search_on_spotify("Rap God")
        self.assertIn("Searched Spotify for Rap God", msg)
        startfile.assert_not_called()
        hotkey.assert_any_call("ctrl", "l")
        hotkey.assert_any_call("ctrl", "a")
        paste.assert_called_once_with("Rap God")
        press.assert_any_call("enter")
        clip_copy.assert_called_with("saved_clip")

        # 3. browser("current") auto-focuses topmost real browser even when Opera GX spawns helper windows,
        #    and "add a new tab and search about artificial intelligence" runs via instant fast-path
        env = WindowsEnvironment(self.brain)
        env.hwnd = 10  # stale non-browser window (e.g. VS Code before minimize)
        win_info = {
            10: {"app": "Code.exe", "title": "VS Code", "hwnd": 10},
            20: {"app": "opera.exe", "title": "Opera Helper", "hwnd": 20},
            30: {"app": "opera.exe", "title": "Google - Opera", "hwnd": 30},
            40: {"app": "opera.exe", "title": "YouTube - Opera", "hwnd": 40},
        }
        rects = {20: (0, 0, 80, 80), 30: (0, 0, 1920, 1040), 40: (0, 0, 1920, 1040)}
        owners = {20: 30, 30: 0, 40: 0}

        def fake_enum(cb, _):
            for h in (10, 20, 30, 40):
                cb(h, None)

        with patch.object(env, "window", side_effect=lambda h=None: win_info.get(h, {"app": "", "title": ""})), \
                patch.object(desktop, "_get_target_app_window", return_value=10), \
                patch.object(desktop, "_force_foreground_window", return_value=True) as fg, \
                patch("win32gui.EnumWindows", side_effect=fake_enum), \
                patch("win32gui.IsWindowVisible", return_value=True), \
                patch("win32gui.GetWindowText", side_effect=lambda h: win_info[h]["title"]), \
                patch("win32gui.GetWindow", side_effect=lambda h, _f: owners[h]), \
                patch("win32gui.IsIconic", return_value=False), \
                patch("win32gui.GetWindowRect", side_effect=lambda h: rects[h]):
            chosen = env.browser("current")
        self.assertEqual(chosen, 30)
        fg.assert_called_once_with(30)

        # Instant fast-path for "add a new tab and search about artificial intelligence"
        self.brain.agent = Mock()
        self.brain.agent.environment = Mock()
        self.brain.agent.environment.browser_new_tab.return_value = Mock(ok=True, message="Opened a new tab.")
        self.brain.agent.environment.browser_search.return_value = Mock(ok=True, message="Searched for artificial intelligence in opera.")
        self.assertTrue(self.brain._quick(
            "Okay, right here in the browser, let's add a new tab and I want you to search about artificial intelligence.",
            1, 0.0,
        ))
        self.brain.agent.environment.browser_new_tab.assert_called_once_with("current")
        self.brain.agent.environment.browser_search.assert_called_once_with("artificial intelligence", "current")

        # 4. "Okay, I want you to pull up Spotify." hits instant open_application (restoring minimized window)
        with patch.object(desktop, "open_application", return_value="Brought Spotify Free to the front.") as opener:
            self.assertTrue(self.brain._quick("Okay, I want you to pull up Spotify.", 1, 0.0))
            opener.assert_called_once_with("spotify")

        # 5. Earlier rhetorical question does not block a trailing standby command
        self.assertTrue(is_sleep("What do you mean by that? Oh my god, okay, stand by."))
        self.assertTrue(is_sleep("Wait, what? Never mind, stand by."))
        self.assertFalse(is_sleep("Okay. Why did you go to sleep?"))
        self.assertFalse(is_sleep("Wait, what? Never stand by."))
        self.assertFalse(is_sleep("Okay, don't go to sleep, stand by."))


if __name__ == "__main__":
    unittest.main()
