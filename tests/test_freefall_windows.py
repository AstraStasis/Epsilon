"""Unit tests for the Windows Freefall computer-use engine integrated into Epsilon.

Covers (100% mocked/headless, zero real OS input):
- epsilon/win_input.py: OUR_TAG SendInput, virtual-screen normalization, held-key release_all,
  Notepad typing pacing & abort, WH_KEYBOARD_LL/WH_MOUSE_LL double-Esc & takeover state machine,
  UIA password-guarded Background Mode invoke/set_value, PostMessageW modifier refusal.
- epsilon/screen_observer.py: ChangeGate 96x60 diff + heartbeat, #N element table with password
  redaction & overlay layer labels, stale-target verification, inspect_region_b64 4x zoom crop.
- epsilon/gui_stream.py: NFKC/zero-width/homoglyph/Tagalog SafetyGate, incremental streaming
  LineParser, line-by-line StreamingGuiRunner (auto/background/drive/dry_run/guide), confirmation
  pause + callback wiring, Guide Mode strict non-acting invariant.
- epsilon/annotator.py + core/actions/agent/brain wiring: Guide shapes render (circle, arrow,
  step, label), Settings validation, guest blocking, and Guide Mode fast-path.
"""
from __future__ import annotations

import multiprocessing as mp
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from epsilon import desktop
from epsilon.actions import WindowsEnvironment, guest_blocked
from epsilon.agent import DOMAINS
from epsilon.annotator import AnnotationManager, normalize_payload, render_annotation
from epsilon.brain import Brain, instant_open_url
from epsilon.core import Settings
from epsilon.gui_stream import (
    Command,
    LineParser,
    REFUSED_TURNS_LIMIT,
    Rejected,
    SafetyGate,
    StreamingGuiRunner,
    is_risky_text,
    is_unreadable_ollama_reply,
    parse_line,
    return_may_send,
)
from epsilon.screen_observer import (
    ChangeGate,
    FrameSnapshot,
    ScreenObserver,
    UIElement,
    blackout_password_fields,
    compute_grid,
    filter_explorer_windows,
    fit_image_long_edge,
    format_element_table,
    inspect_region_b64,
    is_dialog_node,
    verify_element_live,
)
from epsilon.win_input import (
    HeldLayout,
    MAX_TYPE_CHARS,
    OUR_TAG,
    TYPE_GAP_S,
    TargetBinding,
    UserInputMonitor,
    VK_NAMES,
    WindowsSendInput,
    background_post_keys,
    background_post_wheel,
    is_session_deny_combo,
    key_lparam,
    normalize_absolute,
    pace_delay_s,
    parse_combo,
    point_lparam,
    scroll_delta_checked,
    type_refusal,
    uia_invoke_element,
    wheel_units,
)


class WinInputTests(unittest.TestCase):
    def test_virtual_screen_normalization_and_lparams(self):
        # Multi-monitor negative left origin (-1920..1920 => width 3840)
        nx, ny = normalize_absolute(-1920, 0, -1920, 0, 3840, 1080)
        self.assertEqual((nx, ny), (0, 0))
        nx2, ny2 = normalize_absolute(1919, 1079, -1920, 0, 3840, 1080)
        self.assertEqual((nx2, ny2), (65535, 65535))
        self.assertEqual(point_lparam(10, 20), 0x0014000A)
        self.assertEqual(key_lparam(0x0100, 0x1C, False), 0x001C0001)
        self.assertLess(key_lparam(0x0101, 0x1C, False), 0)  # bit 31 set -> signed negative LPARAM

    def test_key_combo_parsing_and_typing_pace(self):
        self.assertEqual(parse_combo("ctrl+shift+t"), ["control", "shift", "t"])
        self.assertEqual(parse_combo("win+r"), ["cmd", "r"])
        self.assertEqual(parse_combo("alt+del"), ["option", "forwarddelete"])
        with self.assertRaises(ValueError):
            parse_combo("ctrl+nonexistentkey")
        self.assertEqual(pace_delay_s(1), 0.0)
        self.assertEqual(pace_delay_s(50), TYPE_GAP_S)
        self.assertEqual(pace_delay_s(1000), TYPE_GAP_S)
        self.assertEqual(pace_delay_s(2000), TYPE_GAP_S)
        self.assertIsNone(type_refusal(MAX_TYPE_CHARS))
        self.assertIn("1001", type_refusal(MAX_TYPE_CHARS + 1))

    def test_sendinput_tags_events_tracks_held_and_releases_all(self):
        sender = WindowsSendInput()
        dispatched = []
        sender._virtual_screen = lambda: (0, 0, 1920, 1080)
        sender._u32 = Mock()
        sender._u32.return_value.MapVirtualKeyW.return_value = 0x1D
        sender._dispatch = lambda inputs: dispatched.extend(inputs)

        sender.hold_key("ctrl")
        sender.mouse_down("left", 400, 300)
        self.assertIn("control", sender.held.keys)
        self.assertIn("left", sender.held.buttons)
        self.assertTrue(all(
            (inp.mi.dwExtraInfo if inp.type == 0 else inp.ki.dwExtraInfo) == OUR_TAG
            for inp in dispatched
        ))

        released = sender.release_all()
        self.assertIn("control", released)
        self.assertIn("mouse:left", released)
        self.assertFalse(sender.held.any_held())

        # Typing stops mid-string when check_abort returns True
        with patch("time.sleep"):
            typed = sender.type_text("abcdef", check_abort=lambda: len(dispatched) > 8)
        self.assertLess(typed, 6)

    def test_user_input_monitor_double_esc_and_mode_takeover(self):
        stopped = []
        taken = []
        mon = UserInputMonitor(
            mode="drive",
            on_stop=stopped.append,
            on_takeover=taken.append,
            esc_window_s=1.0,
            move_threshold_px=25.0,
        )
        # Tagged agent events are ignored completely
        self.assertIsNone(mon.handle_event("key_down", vk=VK_NAMES["escape"], tagged=True, now=1.0))
        self.assertIsNone(mon.handle_event("mouse_down", tagged=True, now=1.1))
        self.assertFalse(mon.interrupted)

        # Tiny mouse jitter (<25 px) is ignored; deliberate move triggers takeover in drive mode
        self.assertIsNone(mon.handle_event("mouse_move", pt=(100, 100), now=2.0))
        self.assertIsNone(mon.handle_event("mouse_move", pt=(110, 105), now=2.1))
        self.assertEqual(mon.handle_event("mouse_move", pt=(140, 100), now=2.2), "takeover")
        self.assertTrue(mon.taken_over.is_set())
        self.assertEqual(taken, ["user_mouse_move"])

        # Background & Guide modes allow normal user input without takeover, yet Esc x2 ALWAYS stops!
        mon.reset()
        mon.set_mode("background")
        self.assertIsNone(mon.handle_event("mouse_move", pt=(0, 0), now=3.0))
        self.assertIsNone(mon.handle_event("mouse_move", pt=(500, 500), now=3.1))
        self.assertIsNone(mon.handle_event("mouse_down", now=3.2))
        self.assertIsNone(mon.handle_event("key_down", vk=ord("A"), now=3.3))
        self.assertFalse(mon.interrupted)

        # Two Escapes >1.0 s apart do not stop; two within 1.0 s stop immediately
        self.assertIsNone(mon.handle_event("key_down", vk=VK_NAMES["escape"], now=5.0))
        self.assertIsNone(mon.handle_event("key_down", vk=VK_NAMES["escape"], now=6.5))
        self.assertEqual(mon.handle_event("key_down", vk=VK_NAMES["escape"], now=7.1), "stop")
        self.assertTrue(mon.stopped.is_set())
        self.assertEqual(stopped, ["double_escape"])

    def test_uia_background_invoke_and_password_guard(self):
        # Password field strictly refused
        pw = Mock(IsPassword=True)
        del pw.CurrentIsPassword
        ok, detail = uia_invoke_element(pw, "type", "secret123")
        self.assertFalse(ok)
        self.assertEqual(detail, "password_field_refused")

        # Regular button invoked without moving pointer
        inv = Mock()
        btn = Mock(IsPassword=False)
        del btn.CurrentIsPassword
        del btn.GetCurrentPatternAs
        btn.GetInvokePattern.return_value = inv
        ok2, detail2 = uia_invoke_element(btn, "press", background=True)
        self.assertTrue(ok2)
        self.assertEqual(detail2, "uia_invoke")
        inv.Invoke.assert_called_once()

        # Modifier shortcuts refused in background PostMessageW mode
        ok3, detail3 = background_post_keys(TargetBinding(hwnd=1, pid=1, start_time=1), ["ctrl", "s"])
        self.assertFalse(ok3)
        self.assertIn("needs_drive_mode", detail3)


class CachedUiaAndRingTests(unittest.TestCase):
    def test_change_gate_and_inspect_region_4x_zoom(self):
        gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
        img1 = Image.new("RGB", (400, 300), (20, 20, 20))
        img2 = Image.new("RGB", (400, 300), (20, 20, 20))
        img3 = Image.new("RGB", (400, 300), (200, 200, 200))

        keep1, changed1, _ = gate.check(img1, now=10.0)
        self.assertTrue(keep1 and changed1)
        keep2, changed2, score2 = gate.check(img2, now=10.5)
        self.assertFalse(keep2 or changed2)
        self.assertEqual(score2, 0.0)
        keep_hb, changed_hb, _ = gate.check(img2, now=12.5)
        self.assertTrue(keep_hb)
        self.assertFalse(changed_hb)
        keep3, changed3, score3 = gate.check(img3, now=12.6)
        self.assertTrue(keep3 and changed3 and score3 > 100.0)

        zoomed = inspect_region_b64(img3, (10, 10, 90, 60), max_edge=640)
        self.assertIsNotNone(zoomed)
        b64, box = zoomed
        self.assertEqual(box, (10, 10, 90, 60))
        self.assertGreater(len(b64), 100)

    def test_element_table_redacts_passwords_and_verifies_stale_target(self):
        live_ok = Mock(CurrentIsPassword=False, CurrentIsOffscreen=False, CurrentName="Export")
        live_ok.CurrentBoundingRectangle = Mock(left=100, top=200, right=200, bottom=240)
        e_btn = UIElement("1", "Export", "ButtonControl", (100, 200, 200, 240), (150, 220), layer="menu", live=live_ok)
        e_pw = UIElement("2", "Password", "EditControl", (100, 260, 300, 290), (200, 275),
                         editable=False, is_password=True, value="SUPER_SECRET")
        lines = format_element_table([e_btn, e_pw], {"left": 0, "top": 0, "width": 1000, "height": 1000})
        self.assertEqual(len(lines), 2)
        self.assertIn('#1 button "Export" (in open menu) @150,220', lines[0])
        self.assertNotIn("SUPER_SECRET", "\n".join(lines))

        ok, _ = verify_element_live(e_btn)
        self.assertTrue(ok)
        # Shifted control becomes stale_target
        live_ok.CurrentBoundingRectangle = Mock(left=600, top=600, right=700, bottom=640)
        ok_stale, err = verify_element_live(e_btn)
        self.assertFalse(ok_stale)
        self.assertEqual(err, "stale_target")


class SafetyGateAndGrammarTests(unittest.TestCase):
    def test_hardened_offline_safety_catches_evasion_and_allows_backout(self):
        # Standard English, zero-width char, Cyrillic homoglyph, NFKC fullwidth, underscore id, Tagalog
        for risky_label in (
            "Send Email",
            "Se\u200bnd",
            "Ѕеnd",          # Cyrillic Ѕ and е
            "Ｓｅｎｄ",       # Fullwidth NFKC
            "send_button",
            "Delete forever",
            "Checkout",
            "Burahin lahat",
            "Ipadala",
            "Bayaran ngayon",
        ):
            self.assertTrue(is_risky_text(risky_label), f"Should flag: {risky_label!r}")

        # Safe labels & dialog back-out buttons pass
        for safe_label in ("Export", "Play Rap God", "Settings", "Cancel", "Close", "No", "Never mind", "Huwag"):
            self.assertFalse(is_risky_text(safe_label), f"Should allow: {safe_label!r}")

        gate = SafetyGate()
        pw_el = UIElement("1", "Password", "EditControl", (0, 0, 100, 30), (50, 15), is_password=True)
        self.assertEqual(gate.assess(Command("el_type", {"n": 1, "text": "abc"}, ""), element=pw_el).action, "deny")

        send_el = UIElement("2", "Ѕеnd", "ButtonControl", (0, 0, 100, 30), (50, 15))
        self.assertEqual(gate.assess(Command("el_press", {"n": 2}, ""), element=send_el).action, "confirm")

        self.assertEqual(gate.assess(parse_line("press shift+del")).action, "confirm")
        self.assertEqual(gate.assess(parse_line('type "rm -rf /tmp/x"')).action, "confirm")
        self.assertEqual(gate.assess(parse_line('step 1 200 300 "Click Delete"')).action, "allow")

    def test_streaming_line_parser_handles_chunks_and_guide_verbs(self):
        elems = {
            1: UIElement("1", "Search", "EditControl", (100, 50, 400, 90), (250, 70)),
            2: UIElement("2", "Play", "ButtonControl", (200, 300, 260, 340), (230, 320)),
        }
        parser = LineParser(region={"left": 0, "top": 0, "width": 1000, "height": 1000}, space="norm1000", elements=elems)
        out = []
        # Split across arbitrary token boundaries + accidental markdown numbering
        for chunk in ("```text\n1. type #1 \"Rap ", "God\"\n- press #2\nstep 1 #2 \"Hit", " Play\"\narrow 100 200 230 320 \"Here\"\ndone \"Done\"\n```"):
            out.extend(parser.feed(chunk))
        out.extend(parser.flush())

        cmds = [c for c in out if isinstance(c, Command)]
        self.assertEqual([c.verb for c in cmds], ["el_type", "el_press", "step", "arrow", "done"])
        self.assertEqual(cmds[0].args["text"], "Rap God")
        self.assertEqual(cmds[1].args["element"].name, "Play")
        self.assertEqual(cmds[2].args["step"], 1)
        self.assertEqual((cmds[3].args["x2"], cmds[3].args["y2"]), (230, 320))
        self.assertIsInstance(parse_line("nonsense foo bar"), Rejected)


class StreamingGuiAndGuideModeTests(unittest.TestCase):
    def setUp(self):
        self.brain = Brain.__new__(Brain)
        self.brain.config = Settings()
        self.brain.epoch = mp.Value("i", 1)
        self.brain.turn = 1
        self.brain.emit = Mock()
        self.brain.tts = Mock()
        self.brain.history = []
        self.brain.speaker = "owner"
        self.brain.pending_confirmation = None
        self.brain.reminders = None
        self.brain.routines = None
        self.brain.notes = None
        self.brain.camera = None
        self.brain.interpreter = None
        self.brain.tasks = None
        self.env = WindowsEnvironment(self.brain)

    def test_streaming_runner_executes_line_by_line_and_falls_back_auto_to_drive(self):
        inv = Mock()
        live_btn = Mock(CurrentIsPassword=False, CurrentIsOffscreen=False, CurrentName="Export")
        live_btn.CurrentBoundingRectangle = Mock(left=100, top=200, right=200, bottom=240)
        del live_btn.GetCurrentPatternAs
        live_btn.IsPassword = False
        live_btn.GetInvokePattern.return_value = inv

        obs = ScreenObserver()
        frame_img = Image.new("RGB", (1000, 1000), (30, 30, 30))
        obs.update_snapshot(
            55,
            [UIElement("1", "Export", "ButtonControl", (100, 200, 200, 240), (150, 220), hwnd=55, live=live_btn)],
            FrameSnapshot(1.0, 55, "Editor", {"left": 0, "top": 0, "width": 1000, "height": 1000}, compute_grid(frame_img), frame_img),
        )
        self.brain.screen_observer = obs

        # Stream two actions: #1 executes via zero-cursor UIA background, ctrl+s falls back to Drive SendInput in auto mode!
        sender = Mock()
        sender.held = Mock(keys=set())
        sender.release_all = Mock()
        execution_order = []

        def fake_stream(*_a, **_kw):
            yield "press #1\n"
            # Line 1 must ALREADY have executed before line 2 is even yielded!
            execution_order.append(("after_line1", inv.Invoke.call_count))
            yield "press ctrl+s\n"
            yield 'done "Exported and saved."\n'

        runner = StreamingGuiRunner(brain=self.brain, observer=obs, sender=sender, use_hooks=False)
        with patch.object(desktop, "_get_target_app_window", return_value=55), \
                patch("epsilon.gui_stream.is_hwnd_uipi_blocked", return_value=False), \
                patch("epsilon.gui_stream.bind_window", return_value=TargetBinding(55, 100, 999)), \
                patch.object(obs, "fresh_jpeg_b64", return_value=("img", {"left": 0, "top": 0, "width": 1000, "height": 1000})), \
                patch.object(obs, "capture_grid", return_value=(10,) * 256), \
                patch.object(obs, "wait_for_change", return_value=(True, 0.1)), \
                patch.object(self.brain, "_tokens", side_effect=fake_stream):
            res = runner.run("Export and save", mode="auto", max_turns=2)

        self.assertTrue(res.ok)
        self.assertEqual(execution_order, [("after_line1", 1)])
        sender.press_keys.assert_called_once_with(["control", "s"])
        sender.release_all.assert_called_once()
        self.assertEqual(res.message, "Exported and saved.")

    def test_streaming_runner_pauses_on_risky_target_for_confirmation(self):
        obs = ScreenObserver()
        obs.update_snapshot(55, [UIElement("1", "Send Message", "ButtonControl", (300, 400, 420, 440), (360, 420), hwnd=55)])
        self.brain.screen_observer = obs

        with patch.object(desktop, "_get_target_app_window", return_value=55), \
                patch("epsilon.gui_stream.is_hwnd_uipi_blocked", return_value=False), \
                patch("epsilon.vision.capture", return_value=("img", {"left": 0, "top": 0, "width": 1000, "height": 1000})), \
                patch.object(self.brain, "_tokens", return_value=iter(["press #1\n"])):
            self.brain.config.gui_takeover_hook = False
            res = self.env.run_gui_task("Send the email")

        self.assertFalse(res.ok)
        self.assertTrue(res.data["needs_confirmation"])
        self.assertIsNotNone(self.brain.pending_confirmation)

    def test_guide_mode_draws_callouts_and_strictly_refuses_actions(self):
        obs = ScreenObserver()
        obs.update_snapshot(55, [UIElement("1", "Export", "ButtonControl", (100, 200, 200, 240), (150, 220), hwnd=55)])
        self.brain.screen_observer = obs
        drawn = []
        self.env._annotate = lambda kind, **kw: drawn.append((kind, kw))

        # Model tries to sneak in a real click + press #1 during Guide Mode: both MUST be refused!
        guide_lines = [
            'say "Click Export in the top left, then pick 1080p."\n',
            'click 150 220\n',
            'press #1\n',
            'step 1 #1 "Open Export"\n',
            'arrow 300 300 150 220 "Here"\n',
            'circle 500 500 40 "Preset"\n',
            'done "Guided."\n',
        ]
        with patch.object(desktop, "_get_target_app_window", return_value=55), \
                patch("epsilon.vision.capture", return_value=("img", {"left": 0, "top": 0, "width": 1000, "height": 1000})), \
                patch.object(self.brain, "_tokens", return_value=iter(guide_lines)), \
                patch("epsilon.win_input.WindowsSendInput.click") as real_click:
            res = self.env.guide_on_screen("How do I export 1080p?")

        self.assertTrue(res.ok)
        real_click.assert_not_called()
        self.assertIn("Click Export", res.message)
        self.assertEqual([k for k, _ in drawn], ["step", "arrow", "circle"])

        # Guide Mode _gui_quick fast-path
        self.brain.agent = Mock(environment=Mock())
        self.brain.agent.environment.guide_on_screen.return_value = Mock(message="Click File then Export.")
        self.assertTrue(self.brain._quick("Guide me on how to export 1080p here", 1, 0.0))
        self.brain.agent.environment.guide_on_screen.assert_called_once()

    def test_annotator_renders_guide_shapes_and_settings_validate(self):
        mgr = AnnotationManager(clock=lambda: 10.0)
        for payload in (
            {"kind": "circle", "point": (300, 300), "radius": 36, "label": "Preset"},
            {"kind": "arrow", "start": (120, 140), "point": (280, 260), "label": "Click"},
            {"kind": "step", "point": (400, 220), "step": 2, "label": "Confirm"},
            {"kind": "label", "point": (500, 120), "label": "Tip"},
        ):
            norm = normalize_payload(payload)
            self.assertEqual(norm["kind"], payload["kind"])
            aid = mgr.add(payload)
            self.assertIsNotNone(aid)
            img, _x, _y = render_annotation(mgr.items[aid], 10.5)
            self.assertGreater(img.width, 16)
            self.assertGreater(img.height, 16)
            self.assertGreater(img.getchannel("A").getextrema()[1], 0)

        # Settings validation + guest blocking + domain registration
        self.assertIn("guide_on_screen", guest_blocked())
        self.assertIn("guide_on_screen", DOMAINS["interface"])
        self.assertIn("guide_on_screen", DOMAINS["vision"])
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "epsilon.json"
            p.write_text('{"computer_use_mode": "background", "gui_takeover_hook": true, "gui_streaming_vlm": true}')
            s = Settings.load(p)
            self.assertEqual(s.computer_use_mode, "background")
            p.write_text('{"computer_use_mode": "invalid"}')
            with self.assertRaises(ValueError):
                Settings.load(p)

    def test_dec16_live_log_fixes_scroll_pronouns_clicks_planner_and_spotify_vlm(self):
        """Regression guard for every failure observed in the 2026-12-16 19:23-19:27 live session."""
        from epsilon.agent import SemanticAgent

        # 1. scroll_page moves cursor into window content center when parked outside (e.g. taskbar) & uses 120-unit WHEEL_DELTA
        with patch.object(desktop, "_get_target_app_window", return_value=88), \
                patch.object(desktop, "_force_foreground_window", return_value=True), \
                patch("win32gui.GetWindowRect", return_value=(0, 0, 1920, 1040)), \
                patch.object(desktop.pyautogui, "position", return_value=(50, 1060)), \
                patch.object(desktop.pyautogui, "moveTo") as mv, \
                patch.object(desktop.pyautogui, "scroll") as scr, \
                patch("time.sleep"):
            out = desktop.scroll_page("down", "little")
        self.assertEqual(out, "Scrolled down.")
        mv.assert_called_once_with(960, 520, duration=0.05)
        self.assertEqual(scr.call_count, 3)
        scr.assert_called_with(-120)

        # 2. "Okay, let's minimize this current window first.", "Maximize that.", "No, I mean, minimize this Visual Studio Code."
        with patch.object(desktop, "minimize_window", return_value="Minimized Code.") as mini, \
                patch.object(desktop, "maximize_window", return_value="Maximized Spotify.") as maxi, \
                patch.object(desktop, "switch_to_app", return_value="Switched to Visual Studio Code.") as sw:
            self.assertTrue(self.brain._quick("Okay, let's minimize this current window first.", 1, 0.0))
            mini.assert_called_once()
            sw.assert_not_called()

            self.assertTrue(self.brain._quick("Maximize that.", 1, 0.0))
            maxi.assert_called_once()
            sw.assert_not_called()

            mini.reset_mock()
            self.assertTrue(self.brain._quick("No, I mean, minimize this Visual Studio Code.", 1, 0.0))
            sw.assert_called_once_with("visual studio code")
            mini.assert_called_once()

        # 3. "You didn't scroll down, let's go ahead." routes to planner/classify instead of pure chat
        with patch.object(self.brain, "_classify", return_value="tool") as clf:
            self.assertEqual(self.brain._route("You didn't scroll down, let's go ahead."), "tool")
            clf.assert_called_once()
        # Pure complaint still stays chat
        self.assertEqual(self.brain._route("You didn't scroll down."), "chat")

        # 4. "Good, I want you to click one of these links." hits _gui_quick directly even with empty Chromium UIA!
        self.brain.agent = Mock(environment=Mock())
        self.brain.agent.environment.click_on_screen.return_value = Mock(message="Clicked Artificial intelligence.")
        self.brain.screen_observer = ScreenObserver()  # empty UIA cache
        with patch.object(desktop, "_get_target_app_window", return_value=88):
            self.assertTrue(self.brain._quick("Good, I want you to click one of these links.", 1, 0.0))
        self.brain.agent.environment.click_on_screen.assert_called_once_with("one of these links", action="click")

        # 5. On-screen Spotify Play fast-path ("Play the music rap guide by Eminem right here, shown in Spotify.")
        self.brain.agent.environment.click_on_screen.reset_mock()
        self.assertTrue(self.brain._quick(
            "Play the music rap guide by Eminem right here, shown in Spotify. Take a look at the screen.", 1, 0.0
        ))
        self.brain.agent.environment.click_on_screen.assert_called_once_with(
            "play button on rap guide by Eminem", action="click"
        )

        # 6. Actions.play_on_spotify automatically falls back to visual VLM click when Spotify CEF UIA doesn't start playback
        with patch.object(desktop, "play_on_spotify",
                          return_value="I searched Spotify for Rap God, though playback didn't start automatically - click the track to play it."), \
                patch.object(desktop, "_find_app_window", return_value=(99, "Spotify Free")), \
                patch.object(self.env, "_locate_universal",
                             return_value={"point": (420, 310), "box": (400, 290, 440, 330), "label": "Play", "hwnd": 99, "elem": None, "source": "vision"}), \
                patch.object(self.env, "_perform_mouse") as pm, \
                patch.object(desktop, "_is_spotify_playing", return_value=(True, "Eminem - Rap God")), \
                patch("time.sleep"):
            sp_res = self.env.play_on_spotify("Rap God")
        self.assertTrue(sp_res.ok and sp_res.verified)
        self.assertIn("Eminem - Rap God", sp_res.message)
        pm.assert_called_once_with((420, 310), "click")

        # 7. Planner prunes redundant look_at_screen immediately before click_on_screen
        from epsilon.agent import Result
        with TemporaryDirectory() as tmp:
            env_mock = Mock()
            env_mock.observe.return_value = {"foreground": {"app": "opera.exe"}}
            env_mock.selected_text.return_value = ""
            clk_fn = Mock(return_value=Result(True, "Clicked link.", True))
            look_fn = Mock(return_value=Result(True, "Saw link.", True))
            env_mock.tools.return_value = {"look_at_screen": look_fn, "click_on_screen": clk_fn}
            env_mock.execute.side_effect = lambda name, fn, args: fn(**args)
            agent = SemanticAgent(self.brain, env_mock, Path(tmp) / "state.json")
            with patch.object(agent, "interpret", return_value={
                "mode": "action",
                "steps": [
                    {"instruction": "Look at the screen", "tool": "look_at_screen"},
                    {"instruction": "Click the link", "tool": "click_on_screen"},
                ],
            }), patch.object(agent, "_json", return_value={
                "decision": "act", "finish_after_action": True,
                "next_action": {"tool": "click_on_screen", "args": {"description": "first link"}},
            }):
                agent.run("Click one of these links")
            called_tools = [c.args[0] for c in env_mock.execute.call_args_list]
            self.assertEqual(called_tools, ["click_on_screen"])

        # 8. Dec 16 20:51-20:55 log fixes: Whisper "Scrolls out a little bit.", "Search, um, and uh, rap god in Spotify.",
        #    "Play to music and Spotify.", and live UIA matching "one of these links" / "one of the links here"
        with patch.object(desktop, "scroll_page", return_value="Scrolled down.") as scr_p:
            self.assertTrue(self.brain._quick("Scrolls out a little bit.", 1, 0.0))
            scr_p.assert_called_once_with("down", "little")

        with patch.object(desktop, "search_on_spotify", return_value="Searched Spotify for rap god.") as sp_s:
            self.assertTrue(self.brain._quick("Search, um, and uh, rap god in Spotify.", 1, 0.0))
            sp_s.assert_called_once_with("rap god")

        with patch.object(desktop, "control_media", return_value="Resumed Spotify.") as media_c:
            self.assertTrue(self.brain._quick("Play to music and Spotify.", 1, 0.0))
            media_c.assert_called_once_with("play", "Spotify")

        from epsilon.screen_observer import match_elements
        link_el = UIElement("1", "Artificial intelligence - Wikipedia", "HyperlinkControl", (200, 300, 620, 340), (410, 320))
        hits1 = match_elements("one of these links", [link_el])
        hits2 = match_elements("one of the links here", [link_el])
        self.assertTrue(hits1 and hits2)
        self.assertEqual(hits1[0][1].name, "Artificial intelligence - Wikipedia")


class FreefallV030UpgradesTests(unittest.TestCase):
    def test_win_input_wheel_range_held_layout_session_deny_and_typing_guards(self):
        # Smooth 40-unit/line wheel math & signed 16-bit overflow guard (#1195)
        self.assertEqual(wheel_units(1), 40)
        self.assertEqual(wheel_units(3), 120)
        self.assertEqual(wheel_units(819), 32760)
        self.assertIsNone(wheel_units(820))
        self.assertEqual(scroll_delta_checked(3, units="lines"), 120)
        with self.assertRaises(ValueError):
            scroll_delta_checked(820, units="lines")
        ok_bg, why_bg = background_post_wheel(TargetBinding(1, 1, 1), 10, 10, dy=820, units="lines")
        self.assertFalse(ok_bg)
        self.assertEqual(why_bg, "scroll_out_of_range")

        # HeldLayout pins layout until all held keys are released (#1561)
        pin = HeldLayout()
        self.assertEqual(pin.for_batch(0x0409), 0x0409)
        pin.after_batch(True, 0x0409)
        self.assertEqual(pin.for_batch(0x040C), 0x0409)  # foreground switched to French, stays US
        self.assertEqual(pin.for_release(0x040C), 0x0409)
        self.assertEqual(pin.for_batch(0x040C), 0x040C)  # cleared after release

        # Session deny chords & typing guards (#1105, #1129, #939)
        self.assertTrue(is_session_deny_combo(["win", "l"]))
        self.assertTrue(is_session_deny_combo(["ctrl", "alt", "del"]))
        self.assertFalse(is_session_deny_combo(["ctrl", "c"]))

        sender = WindowsSendInput()
        sender._u32 = Mock()
        sender._u32.return_value.MapVirtualKeyW.return_value = 0x1D
        sender._u32.return_value.GetAsyncKeyState.return_value = 0
        sender._u32.return_value.GetForegroundWindow.return_value = 42
        sender._dispatch = Mock()

        with self.assertRaises(PermissionError):
            sender.press_keys(["win", "l"])
        with self.assertRaises(ValueError):
            sender.type_text("a" * (MAX_TYPE_CHARS + 1))

        # Cannot type while agent holds Ctrl
        sender.held.keys.add("control")
        with self.assertRaises(RuntimeError):
            sender.type_text("hello")
        sender.held.keys.clear()

        # Stops typing immediately if foreground focus switches away mid-line
        fg_seq = iter([42, 42, 99, 99])
        sender._u32.return_value.GetForegroundWindow.side_effect = lambda: next(fg_seq, 99)
        with patch("time.sleep"):
            typed = sender.type_text("abcdef", expected_hwnd=42)
        self.assertEqual(typed, 2)

    def test_uia_dialog_detection_explorer_filter_long_edge_fit_and_password_blackout(self):
        # Dialog detection covers IsDialog, WindowIsModal, Win32 #32770, and nested Window
        self.assertTrue(is_dialog_node(control_type_id=50033, is_dialog=True))
        self.assertTrue(is_dialog_node(control_type_id=50032, is_modal=True))
        self.assertTrue(is_dialog_node(control_type_id=50032, class_name="#32770"))
        self.assertFalse(is_dialog_node(control_type_id=50033, class_name="#32770"))
        self.assertFalse(is_dialog_node(control_type_id=50032, depth=0))

        # Explorer shell windows filtered only when a folder window is present
        wins = [(1, "CabinetWClass"), (2, "Progman"), (3, "Shell_TrayWnd"), (4, "WorkerW")]
        self.assertEqual(filter_explorer_windows(wins), [1])
        self.assertEqual(filter_explorer_windows([(2, "Progman"), (5, "Notepad")]), [2, 5])

        # Long-edge scaling caps both portrait and landscape frames
        portrait = fit_image_long_edge(Image.new("RGB", (2160, 3840), (10, 10, 10)), 1920)
        self.assertEqual(portrait.size, (1080, 1920))
        landscape = fit_image_long_edge(Image.new("RGB", (3840, 2160), (10, 10, 10)), 1920)
        self.assertEqual(landscape.size, (1920, 1080))

        # Password box pixel blackout masks only the password rect
        img = Image.new("RGB", (200, 100), (240, 240, 240))
        pw_el = UIElement("1", "Password", "EditControl", (40, 20, 120, 50), (80, 35), is_password=True)
        masked = blackout_password_fields(img, [pw_el], {"left": 0, "top": 0, "width": 200, "height": 100})
        self.assertEqual(masked.getpixel((80, 35)), (0, 0, 0))
        self.assertEqual(masked.getpixel((5, 5)), (240, 240, 240))

        # Element table includes dialog text
        ok_el = UIElement("2", "OK", "ButtonControl", (50, 50, 110, 80), (80, 65),
                          layer="dialog", dialog="Delete report? This cannot be undone.")
        tbl = format_element_table([ok_el], {"left": 0, "top": 0, "width": 200, "height": 100})
        self.assertIn('[dialog: "Delete report? This cannot be undone."]', tbl[0])

    def test_hardened_safety_gate_dialog_context_defender_powershell_and_return_composer(self):
        gate = SafetyGate()

        # Clicking generic "OK" inside a delete dialog asks for confirmation; "Cancel" stays allowed
        ok_btn = UIElement("1", "OK", "ButtonControl", (0, 0, 60, 30), (30, 15),
                           layer="dialog", dialog="Delete report? This cannot be undone.")
        cancel_btn = UIElement("2", "Cancel", "ButtonControl", (70, 0, 130, 30), (100, 15),
                               layer="dialog", dialog="Delete report? This cannot be undone.")
        self.assertEqual(gate.assess(Command("el_press", {"n": 1}, "press #1"), element=ok_btn).action, "confirm")
        self.assertEqual(gate.assess(Command("el_press", {"n": 2}, "press #2"), element=cancel_btn).action, "allow")

        # Encoded PowerShell & disabling Microsoft Defender are hard-denied
        for denied_cmd in (
            'type "powershell -enc SQBFAFgA"',
            'type "pwsh.exe -NoProfile -e SQBFAFgA"',
            'type "powershell \u2014EncodedCommand SQBFAFgA"',
            'type "Set-MpPreference -DisableRealtimeMonitoring $true"',
            'type "Add-MpPreference -ExclusionPath C:\\\\Temp"',
        ):
            self.assertEqual(gate.assess(parse_line(denied_cmd)).action, "deny", denied_cmd)

        # Caret obfuscation, zero-width marks, Start-Process wrappers, and Defender tweaks require confirmation
        for ask_cmd in (
            'type "cmd /c d^el /f C:\\\\x"',
            'type "c\u00adall start diskpart"',
            'type "Start-Process shutdown /s"',
            'type "sc stop WinDefend"',
            'type "Set-MpPreference -DisableRealtimeMonitoring $false"',
            'type "vssadmin delete shadows /all"',
        ):
            self.assertEqual(gate.assess(parse_line(ask_cmd)).action, "confirm", ask_cmd)

        # Session deny chord & typing while Ctrl held are hard-denied
        self.assertEqual(gate.assess(parse_line("press win+l")).action, "deny")
        self.assertEqual(gate.assess(parse_line('type "hello"'), held_keys={"control"}).action, "deny")

        # Return-may-send asks in chat composers, allows search bars and code editors
        composer = UIElement("3", "Message #general", "EditControl", (0, 0, 300, 40), (150, 20), editable=True)
        search_box = UIElement("4", "Search", "EditControl", (0, 0, 300, 40), (150, 20), editable=True)
        self.assertTrue(return_may_send(composer, "discord.exe"))
        self.assertFalse(return_may_send(composer, "code.exe"))
        self.assertFalse(return_may_send(search_box, "discord.exe"))
        self.assertEqual(
            gate.assess(parse_line("press return"), focused_element=composer, app_name="discord.exe").action,
            "confirm",
        )
        self.assertEqual(
            gate.assess(parse_line("press return"), focused_element=search_box, app_name="discord.exe").action,
            "allow",
        )

    def test_streaming_runner_rejection_skip_refused_streak_ollama_retry_and_truncation(self):
        # Scroll parses into smooth 40-px Windows lines
        sc = parse_line("scroll 500 500 0 360", region={"left": 0, "top": 0, "width": 1000, "height": 1000})
        self.assertEqual((sc.args["dy"], sc.args["units"]), (9, "lines"))

        # 1. After a rejected line, remaining lines skip EXCEPT `release` so held keys don't stick
        brain = Mock()
        brain.config = Settings()
        brain._last_stream_truncated = False
        brain._tokens.side_effect = [
            iter(["not_a_valid_command\n", "press return\n", "release shift\n"]),
            iter(['done "Recovered."\n']),
        ]
        sender = Mock()
        sender.held = Mock(keys=set())
        runner = StreamingGuiRunner(brain=brain, sender=sender, use_hooks=False)
        with patch("epsilon.desktop._get_target_app_window", return_value=0), \
                patch("epsilon.vision.capture", return_value=("IMG", {"left": 0, "top": 0, "width": 1000, "height": 1000})):
            res = runner.run("Test skip after rejection", mode="drive", max_turns=2)
        self.assertTrue(res.ok)
        sender.press_keys.assert_not_called()
        sender.release_key.assert_called_once_with("shift")

        # 2. Three consecutive all-refused turns stop early instead of burning max_turns (#1226)
        brain_ref = Mock()
        brain_ref.config = Settings()
        brain_ref._last_stream_truncated = False
        brain_ref._tokens.side_effect = [iter(["press win+r\n"]) for _ in range(6)]
        sender_ref = Mock()
        sender_ref.held = Mock(keys=set())
        runner_ref = StreamingGuiRunner(brain=brain_ref, sender=sender_ref, use_hooks=False)
        with patch("epsilon.desktop._get_target_app_window", return_value=0), \
                patch("epsilon.vision.capture", return_value=("IMG", {"left": 0, "top": 0, "width": 1000, "height": 1000})):
            res_ref = runner_ref.run("Run dialog in bg", mode="background", max_turns=6)
        self.assertFalse(res_ref.ok)
        self.assertEqual(brain_ref._tokens.call_count, REFUSED_TURNS_LIMIT)
        self.assertIn("refused", res_ref.message.lower())

        # 3. Ollama Qwen unreadable XML parse error retries once automatically (#1060)
        self.assertTrue(is_unreadable_ollama_reply(RuntimeError("XML syntax error on line 3: unexpected EOF")))
        self.assertFalse(is_unreadable_ollama_reply(RuntimeError("connection refused")))
        brain_xml = Mock()
        brain_xml.config = Settings()
        brain_xml._last_stream_truncated = False

        def _xml_fail():
            raise RuntimeError("qwen tool call parsing failed: XML syntax error")
            yield ""  # pragma: no cover

        brain_xml._tokens.side_effect = [_xml_fail(), iter(['done "Fixed after retry."\n'])]
        sender_xml = Mock()
        sender_xml.held = Mock(keys=set())
        runner_xml = StreamingGuiRunner(brain=brain_xml, sender=sender_xml, use_hooks=False)
        with patch("epsilon.desktop._get_target_app_window", return_value=0), \
                patch("epsilon.vision.capture", return_value=("IMG", {"left": 0, "top": 0, "width": 1000, "height": 1000})):
            res_xml = runner_xml.run("Recover from Ollama XML glitch", mode="drive", max_turns=2)
        self.assertTrue(res_xml.ok)
        self.assertEqual(res_xml.message, "Fixed after retry.")
        self.assertEqual(brain_xml._tokens.call_count, 2)

        # 4. Mid-line token truncation discards partial coordinate instead of clicking wrong spot
        brain_cut = Mock()
        brain_cut.config = Settings()
        brain_cut._last_stream_truncated = True
        brain_cut._tokens.side_effect = [
            iter(["click 640 3"]),  # no trailing newline + truncated!
            iter(['done "Sent full line."\n']),
        ]
        sender_cut = Mock()
        sender_cut.held = Mock(keys=set())
        runner_cut = StreamingGuiRunner(brain=brain_cut, sender=sender_cut, use_hooks=False)
        with patch("epsilon.desktop._get_target_app_window", return_value=0), \
                patch("epsilon.vision.capture", return_value=("IMG", {"left": 0, "top": 0, "width": 1000, "height": 1000})):
            res_cut = runner_cut.run("Test token truncation", mode="drive", max_turns=2)
        self.assertTrue(res_cut.ok)
        sender_cut.click.assert_not_called()

    def test_instant_spoken_bare_domain_url_opening(self):
        self.assertEqual(instant_open_url("Open Amazon.com."), "https://Amazon.com")
        self.assertEqual(instant_open_url("please go to github.com/walidboulanouar/freefall"), "https://github.com/walidboulanouar/freefall")
        self.assertEqual(instant_open_url("Open shopee.ph."), "https://shopee.ph")
        self.assertEqual(instant_open_url("open https://docs.python.org/3/"), "https://docs.python.org/3/")
        self.assertEqual(instant_open_url("open localhost:8080"), "http://localhost:8080")
        # Local files, apps, and bundle IDs stay non-URL
        for non_url in (
            "Open Notes.",
            "Open budget.csv",
            "Open main.py",
            "Open Safari.app.",
            "Open com.example.app",
            "Open Spotify.",
        ):
            self.assertIsNone(instant_open_url(non_url), non_url)

        # End-to-end Brain._quick opens spoken bare domain instantaneously
        brain = Brain.__new__(Brain)
        brain.config = Settings()
        brain.epoch = mp.Value("i", 1)
        brain.turn = 1
        brain.history = []
        brain.speaker = "owner"
        brain.tts = Mock()
        brain.emit = Mock()
        brain.memory = None
        brain.reminders = Mock(path=Path("reminders.json"))
        brain.routines = None
        brain.notes = None
        brain.camera = None
        brain.interpreter = None
        brain.tasks = None
        brain._say = Mock()
        with patch.object(desktop, "open_url", return_value="Opened https://github.com.") as open_u:
            self.assertTrue(brain._quick("Open github.com.", 1, 0.0))
            open_u.assert_called_once_with("https://github.com")

    def test_dec18_live_log_latency_paint_spotify_and_explorer_fixes(self):
        """Regression guard for every latency & correctness issue from the 2026-12-18 13:57-14:07 live run."""
        from epsilon.agent import Result, SemanticAgent
        from epsilon.screen_observer import match_elements

        brain = Brain.__new__(Brain)
        brain.config = Settings()
        brain.epoch = mp.Value("i", 1)
        brain.turn = 1
        brain.history = []
        brain.speaker = "owner"
        brain.tts = Mock()
        brain.emit = Mock()
        brain.memory = None
        brain.reminders = Mock(path=Path("reminders.json"))
        brain.routines = None
        brain.notes = None
        brain.camera = None
        brain.interpreter = None
        brain.tasks = None
        brain.screen_observer = None
        brain.pending_confirmation = None
        brain._say = Mock()
        env_mock = Mock()
        env_mock.browser_new_tab.return_value = Result(True, "Opened a new tab.", True)
        env_mock.click_on_screen.return_value = Result(True, "Clicked product.", True)
        env_mock.play_on_spotify.return_value = Result(True, "Now playing Stranger Than Heaven on Spotify.", True)
        env_mock.show_in_explorer.return_value = Result(True, "Opened File Explorer at Documents with AI_Essay.docx selected.", True)
        brain.agent = Mock(environment=env_mock, state={"last_document": r"C:\Users\User\Documents\AI_Essay.docx"})

        # Turn 6: instant new tab with trailing "for this browser"
        self.assertTrue(brain._quick("Okay, and let's add a new tab for this browser.", 1, 0.0))
        env_mock.browser_new_tab.assert_called_once_with("current")

        # Turn 7: instant bare-domain URL with "let's" and ", I guess."
        with patch.object(desktop, "open_url", return_value="Opened https://Amazon.com.") as open_u:
            self.assertTrue(brain._quick("Okay, and let's go to Amazon.com, I guess.", 1, 0.0))
            open_u.assert_called_once_with("https://Amazon.com")

        # Turn 9: instant scroll with trailing "in this"
        with patch.object(desktop, "scroll_page", return_value="Scrolled down.") as scr_p:
            self.assertTrue(brain._quick("Okay, let's scroll a little bit in this.", 1, 0.0))
            scr_p.assert_called_once_with("down", "little")

        # Turn 10: "I'd like you to click one of these products shown." -> instant click_on_screen + UIA match + _point_matches
        with patch.object(desktop, "_get_target_app_window", return_value=77):
            self.assertTrue(brain._quick("Okay, I'd like you to click one of these products shown.", 1, 0.0))
            env_mock.click_on_screen.assert_called_once_with("one of these products shown", action="click")

        prod_el = UIElement("1", "Wireless Headphones Noise Cancelling", "HyperlinkControl", (200, 260, 480, 460), (340, 360))
        self.assertTrue(match_elements("a product on the Amazon page", [prod_el]))
        self.assertTrue(match_elements("one of these products shown", [prod_el]))

        fake_ctrl = Mock(Name="Wireless Headphones Noise Cancelling", ControlTypeName="HyperlinkControl")
        with patch("uiautomation.UIAutomationInitializerInThread"), \
                patch("uiautomation.ControlFromPoint", return_value=fake_ctrl):
            self.assertTrue(WindowsEnvironment._point_matches(
                (340, 360), "a product on the Amazon page", "product", allow_opaque_vlm=True
            ))

        # Turn 13: "pull up Spotify, and I want you to play stranger than heaven" -> instant play_on_spotify
        self.assertTrue(brain._quick(
            "Okay, that is cool. I want you to do now is let's pull up Spotify, and I want you to play stranger than heaven.",
            1, 0.0,
        ))
        env_mock.play_on_spotify.assert_called_once_with("stranger than heaven")

        # Turn 18: Auto mode coordinate clicks use real SendInput (NOT ignored bg_post_click) + dedup same-turn repeats
        paint_brain = Mock()
        paint_brain.config = Settings()
        paint_brain._last_stream_truncated = False
        paint_brain._tokens.side_effect = [
            iter(["click 500 78\n", "click 500 78\n", "click 500 78\n", 'done "Clicked once."\n']),
        ]
        paint_sender = Mock()
        paint_sender.held = Mock(keys=set())
        paint_runner = StreamingGuiRunner(brain=paint_brain, sender=paint_sender, use_hooks=False)
        with patch("epsilon.desktop._get_target_app_window", return_value=123), \
                patch("epsilon.gui_stream.bind_window", return_value=TargetBinding(123, 999, 1)), \
                patch("epsilon.gui_stream.background_post_click") as bg_clk, \
                patch("epsilon.vision.capture", return_value=("IMG", {"left": 0, "top": 0, "width": 1000, "height": 1000})):
            paint_res = paint_runner.run("Draw a circle in MS Paint", mode="auto", max_turns=2)
        self.assertTrue(paint_res.ok)
        bg_clk.assert_not_called()
        self.assertEqual(paint_sender.click.call_count, 1)

        # Turn 25: "Can you pull that up in file explorer?" -> instant show_in_explorer + agent pruning
        self.assertTrue(brain._quick("Can you pull that up in file explorer?", 1, 0.0))
        env_mock.show_in_explorer.assert_called_once_with("")

        with TemporaryDirectory() as tmp:
            doc = Path(tmp) / "AI_Essay.docx"
            doc.write_text("essay", encoding="utf-8")
            env_real = WindowsEnvironment(brain)
            env_real.agent = Mock(state={"last_document": str(doc)})
            with patch("subprocess.Popen") as popen_p:
                r_exp = env_real.show_in_explorer(tmp)
            self.assertTrue(r_exp.ok and r_exp.verified)
            popen_p.assert_called_once_with(["explorer", f"/select,{doc}"])

            # Agent prunes leading open_application & trailing answer_from_observation around show_in_explorer,
            # and rewrites draw look_at_screen -> run_gui_task
            ag_env = Mock()
            ag_env.observe.return_value = {"foreground": {"app": "mspaint.exe"}}
            ag_env.selected_text.return_value = ""
            show_fn = Mock(return_value=Result(True, "Opened Explorer.", True))
            gui_fn = Mock(return_value=Result(True, "Drew circle.", True))
            ag_env.tools.return_value = {
                "open_application": Mock(return_value=Result(True, "Opened.", True)),
                "show_in_explorer": show_fn,
                "answer_from_observation": Mock(return_value=Result(True, "No.", False)),
                "look_at_screen": Mock(return_value=Result(True, "Tools.", True)),
                "run_gui_task": gui_fn,
            }
            ag_env.execute.side_effect = lambda name, fn, args: fn(**args)
            agent = SemanticAgent(brain, ag_env, Path(tmp) / "state.json")
            with patch.object(agent, "interpret", return_value={
                "mode": "action",
                "steps": [
                    {"instruction": "Open Explorer", "tool": "open_application"},
                    {"instruction": "Show file", "tool": "show_in_explorer"},
                    {"instruction": "Check file", "tool": "answer_from_observation"},
                ],
            }), patch.object(agent, "_json", return_value={
                "decision": "act", "finish_after_action": True,
                "next_action": {"tool": "show_in_explorer", "args": {"path": ""}},
            }):
                agent.run("Show that in file explorer")
            self.assertEqual([c.args[0] for c in ag_env.execute.call_args_list], ["show_in_explorer"])

            ag_env.execute.reset_mock()
            with patch.object(agent, "interpret", return_value={
                "mode": "action",
                "steps": [{"instruction": "Draw in Paint", "tool": "look_at_screen"}],
            }), patch.object(agent, "_json", return_value={
                "decision": "act", "finish_after_action": True,
                "next_action": {"tool": "run_gui_task", "args": {"goal": "Draw a circle"}},
            }):
                agent.run("Could you try and draw something?")
            self.assertEqual([c.args[0] for c in ag_env.execute.call_args_list], ["run_gui_task"])

    def test_dec18_afternoon_spotify_next_track_and_instant_click_fixes(self):
        """Regression guard for every issue from the 2026-12-18 14:17-14:21 live run."""
        from epsilon.agent import Result

        # 1. Spotify center-pane bounds exclude left Library, right Queue panel, top search, and bottom transport (Next!)
        cl, ct, cr, cb = desktop._spotify_center_bounds((0, 0, 1920, 1080))
        self.assertGreaterEqual(cl, 280)
        self.assertLessEqual(cr, 1660)
        self.assertGreaterEqual(ct, 110)
        self.assertLessEqual(cb, 960)
        self.assertTrue(desktop._spotify_track_matches("Artist - Stranger Than Heaven", "Stranger Than Heaven"))
        self.assertFalse(desktop._spotify_track_matches("9Lana - DYNA MIND", "Stranger Than Heaven"))
        self.assertFalse(desktop._spotify_track_matches("9Lana - BALALAIKA", "Stranger Than Heaven"))

        # 2. _locate_spotify_result ignores bottom transport "Next" & sidebar "Play 9Lana", picks center-pane match
        brain = Brain.__new__(Brain)
        brain.config = Settings()
        brain.epoch = mp.Value("i", 1)
        brain.turn = 1
        brain.history = [{"role": "user", "content": "pull up Spotify"}]
        brain.speaker = "owner"
        brain.tts = Mock()
        brain.emit = Mock()
        brain.memory = None
        brain.reminders = Mock(path=Path("reminders.json"))
        brain.routines = None
        brain.notes = None
        brain.camera = None
        brain.interpreter = None
        brain.tasks = None
        brain.pending_confirmation = None
        brain._say = Mock()

        obs = ScreenObserver()
        next_btn = UIElement("1", "Next", "ButtonControl", (960, 1000, 1000, 1040), (980, 1020))
        sidebar_btn = UIElement("2", "Play 9Lana - BALALAIKA", "ButtonControl", (80, 300, 140, 340), (110, 320))
        queue_btn = UIElement("3", "Play 9Lana - DYNA MIND", "ButtonControl", (1700, 400, 1760, 440), (1730, 420))
        target_btn = UIElement("4", "Play Stranger Than Heaven", "ButtonControl", (600, 280, 660, 340), (630, 310))
        obs.refresh_now = Mock(return_value=[next_btn, sidebar_btn, queue_btn, target_btn])
        brain.screen_observer = obs

        env_real = WindowsEnvironment(brain)
        with patch("win32gui.GetWindowRect", return_value=(0, 0, 1920, 1080)):
            picked = env_real._locate_spotify_result(77, "Stranger Than Heaven")
        self.assertIsNotNone(picked)
        self.assertEqual(picked["label"], "Play Stranger Than Heaven")
        self.assertEqual(picked["point"], (630, 310))

        # 3. play_on_spotify NEVER claims success if playback stays on an unrelated song (9Lana - DYNA MIND)
        with patch.object(desktop, "play_on_spotify",
                          return_value="I searched Spotify for Stranger Than Heaven, though playback didn't start automatically - click the track to play it."), \
                patch.object(desktop, "_find_app_window", return_value=(77, "9Lana - BALALAIKA")), \
                patch.object(env_real, "_locate_spotify_result",
                             return_value={"point": (630, 310), "box": (600, 280, 660, 340), "label": "Stranger Than Heaven", "hwnd": 77, "elem": None, "source": "vision_spotify_center"}), \
                patch.object(env_real, "_perform_mouse"), \
                patch.object(desktop, "_is_spotify_playing", return_value=(True, "9Lana - DYNA MIND")), \
                patch("time.sleep"):
            bad_res = env_real.play_on_spotify("Stranger Than Heaven")
        self.assertFalse(bad_res.ok)
        self.assertIn("stayed on 9Lana - DYNA MIND", bad_res.message)

        # 4. Instant routing for Turns 3, 4, 6, 8, 9, 11, 12, 14 (0 LLM calls)
        env_mock = Mock()
        env_mock.browser_new_tab.return_value = Result(True, "Opened a new tab.", True)
        env_mock.browser_navigate.return_value = Result(True, "Navigated to Amazon.com.", True)
        env_mock.click_on_screen.return_value = Result(True, "Clicked Add to Cart.", True)
        env_mock.play_on_spotify.return_value = Result(True, "Now playing Stranger Than Heaven on Spotify.", True)
        brain.agent = Mock(environment=env_mock, state={})
        brain.screen_observer = None

        with patch.object(desktop, "minimize_window", return_value="Minimized VS Code.") as min_w:
            self.assertTrue(brain._quick("Okay, let's start by minimizing this current window.", 1, 0.0))
            min_w.assert_called_once()

        self.assertTrue(brain._quick("Alright, let's add a new tab in this browser and I want you to go to Amazon.com.", 1, 0.0))
        env_mock.browser_new_tab.assert_called_once_with("current")
        env_mock.browser_navigate.assert_called_once_with("https://Amazon.com", "current")

        with patch.object(desktop, "scroll_page", return_value="Scrolled down.") as scr_p:
            self.assertTrue(brain._quick("More. Scroll down more.", 1, 0.0))
            scr_p.assert_called_once_with("down", "medium")

        with patch.object(desktop, "_get_target_app_window", return_value=88):
            self.assertTrue(brain._quick("Okay, I want you to click Add to Cart.", 1, 0.0))
            env_mock.click_on_screen.assert_called_once_with("add to cart", action="click")

        for phrase in (
            "Alright, okay, that's good. Okay, now I want you to pull up Spotify and I want you to play, um, Stranger Than Heaven.",
            "It is open and active, just pull it out and search, or play Stranger Than Heaven.",
            "Okay, stop that. I did say to play Stranger than Heaven, not the current one.",
            "Okay, good. Okay, now I want you to play Stranger Than Heaven.",
        ):
            env_mock.play_on_spotify.reset_mock()
            self.assertTrue(brain._quick(phrase, 1, 0.0), phrase)
            env_mock.play_on_spotify.assert_called_once()
            self.assertEqual(env_mock.play_on_spotify.call_args.args[0].lower(), "stranger than heaven", phrase)


if __name__ == "__main__":
    unittest.main()
