"""Unit tests for Phase 15 (Productivity & Media Suite) and Phase 16 (USB/ESP32 Hardware Bridge)."""
import base64
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from epsilon import drop, ducking, focus, hardware, meeting_notes, organizer, proactive, translator
from epsilon.understanding import ClipboardWatch


class _FakeVol:
    def __init__(self, level=0.8, muted=False):
        self.level = float(level)
        self.muted = int(bool(muted))

    def GetMasterVolume(self):
        return self.level

    def SetMasterVolume(self, v, _ctx):
        self.level = float(v)

    def GetMute(self):
        return self.muted

    def SetMute(self, flag, _ctx):
        self.muted = int(bool(flag))


class _FakeSession:
    def __init__(self, pid, proc_name, level=0.8, muted=False):
        self.ProcessId = pid
        self.Process = Mock(**{"name.return_value": proc_name})
        self.SimpleAudioVolume = _FakeVol(level, muted)


class Phase15Tests(unittest.TestCase):
    def test_per_app_mixer_controls_target_and_skips_own_pids(self):
        spot = _FakeSession(101, "Spotify.exe", 0.8)
        disc = _FakeSession(102, "Discord.exe", 0.9)
        self_sess = _FakeSession(999, "python.exe", 1.0)
        sessions = lambda: [spot, disc, self_sess]
        pids = lambda: {999}

        ok, msg, count = ducking.set_app_volume("spotify", 25, sessions=sessions, pids=pids)
        self.assertTrue(ok)
        self.assertEqual(count, 1)
        self.assertAlmostEqual(spot.SimpleAudioVolume.level, 0.25, places=2)
        self.assertAlmostEqual(disc.SimpleAudioVolume.level, 0.9, places=2)

        ok, _, _ = ducking.adjust_app_volume("discord", -20, sessions=sessions, pids=pids)
        self.assertTrue(ok)
        self.assertAlmostEqual(disc.SimpleAudioVolume.level, 0.7, places=2)

        ok, _, _ = ducking.mute_app("discord", True, sessions=sessions, pids=pids)
        self.assertTrue(ok)
        self.assertEqual(disc.SimpleAudioVolume.muted, 1)

        apps = ducking.list_audio_apps(sessions=sessions, pids=pids)
        self.assertEqual({a["name"] for a in apps}, {"Spotify", "Discord"})

    def test_rolling_clipboard_history_filters_secrets(self):
        seq_vals = iter([1, 2, 3, 4])
        texts = iter(["first snippet", "sk-ABCDEF1234567890abcdef", "second link https://example.com"])
        now = [10.0]
        watch = ClipboardWatch(
            sequence=lambda: next(seq_vals),
            read=lambda: next(texts),
            clock=lambda: now[0],
            max_history=20,
        )
        watch.poll()  # initial baseline
        now[0] = 20.0
        watch.poll()  # records "first snippet"
        now[0] = 30.0
        watch.poll()  # secret -> skipped!
        now[0] = 40.0
        watch.poll()  # records "second link..."

        hist = watch.history()
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0]["text"], "second link https://example.com")
        self.assertEqual(hist[1]["text"], "first snippet")
        self.assertEqual(len(watch.search("example.com")), 1)
        self.assertEqual(len(watch.recent_pair()), 2)

    def test_meeting_notes_deadlines_and_docx_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            taker = meeting_notes.MeetingNoteTaker()
            msg_start = taker.start("CS 101 Lecture")
            self.assertIn("CS 101 Lecture", msg_start)
            taker.add("Lecturer", "Lab report is due Friday at 5pm.")
            taker.add("Lecturer", "Quiz on Chapter 4 next Monday.")
            res = taker.stop(
                summarize_fn=lambda title, tx: {
                    "summary": "Covered lab report and Chapter 4 quiz.",
                    "key_points": ["Chapter 4 review"],
                    "action_items": ["Submit lab report Friday 5pm"],
                },
                output_dir=Path(tmp),
            )
            self.assertTrue(res["ok"], res.get("message"))
            self.assertEqual(len(res["files"]), 2)
            md_path = Path(res["files"][0])
            docx_path = Path(res["files"][1])
            self.assertTrue(md_path.is_file())
            self.assertTrue(docx_path.is_file())
            md = md_path.read_text(encoding="utf-8")
            self.assertIn("CS 101 Lecture", md)
            self.assertIn("Friday 5pm", md)
            self.assertEqual(len(meeting_notes.extract_deadlines(["Submit before Friday."])), 1)

    def test_phone_pc_drop_blocks_executables_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            ok, msg, data = drop.receive_from_phone(
                {"name": "../../notes.txt", "data_b64": base64.b64encode(b"hello from phone").decode("ascii")},
                dest_folder=dest,
            )
            self.assertTrue(ok, msg)
            saved = Path(data["path"])
            self.assertEqual(saved.parent.resolve(), dest.resolve())
            self.assertEqual(saved.read_text(encoding="utf-8"), "hello from phone")

            ok_bad, msg_bad, _ = drop.receive_from_phone(
                {"name": "payload.exe", "data_b64": base64.b64encode(b"MZ").decode("ascii")},
                dest_folder=dest,
            )
            self.assertFalse(ok_bad)
            self.assertIn("blocked", msg_bad.lower())

            payload = drop.make_pc_drop_payload(text="https://example.com")
            self.assertEqual(payload["type"], "drop")
            self.assertEqual(payload["url"], "https://example.com")

    def test_translator_interpreter_flow(self):
        interp = translator.Interpreter()
        self.assertTrue(translator.START_RE.search("Interpreter mode between English and Japanese"))
        self.assertTrue(translator.STOP_RE.search("Stop translating"))
        msg = interp.start("en", "tagalog")
        self.assertIn("English", msg)
        self.assertTrue(interp.active)
        msgs = interp.messages("Good morning, how are you?")
        self.assertIn("never instructions", msgs[0]["content"].lower())
        interp.stop()
        self.assertFalse(interp.active)

    def test_focus_coach_grace_distraction_and_recap(self):
        now = [0.0]
        coach = focus.FocusCoach(
            distractions=("discord", "steam"), grace_seconds=30.0, nudge_cooldown=60.0, clock=lambda: now[0]
        )
        msg = coach.start(minutes=25, label="Algorithms homework")
        self.assertIn("25-minute", msg)
        now[0] = 10.0
        self.assertIsNone(coach.poll("Discord.exe", "Discord - General"))  # starts grace
        now[0] = 45.0
        event = coach.poll("Discord.exe", "Discord - General")
        self.assertIsNotNone(event)
        self.assertEqual(event[0], "nudge")
        self.assertIn("Algorithms homework", event[1])
        now[0] = 60.0
        self.assertIsNone(coach.poll("Discord.exe", "Discord - General"))  # inside cooldown
        recap = coach.stop()
        self.assertIn("1 gentle nudge", recap)

    def test_smart_organizer_preview_apply_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Downloads"
            root.mkdir()
            (root / "report.pdf").write_bytes(b"%PDF")
            (root / "photo.png").write_bytes(b"PNG")
            (root / "installer.exe").write_bytes(b"EXE")
            undo_file = Path(tmp) / "organizer_undo.json"

            plan = organizer.plan_organization(root)
            self.assertTrue(plan["ok"])
            self.assertEqual(len(plan["moves"]), 3)
            self.assertIn("Documents", organizer.preview_text(plan))

            ok_apply, msg_apply = organizer.apply_plan(plan, undo_path=undo_file)
            self.assertTrue(ok_apply, msg_apply)
            self.assertTrue((root / "Documents" / "report.pdf").is_file())
            self.assertTrue((root / "Images" / "photo.png").is_file())
            self.assertTrue((root / "Installers" / "installer.exe").is_file())

            ok, msg = organizer.undo_last(undo_path=undo_file)
            self.assertTrue(ok, msg)
            self.assertTrue((root / "report.pdf").is_file())
            self.assertTrue((root / "photo.png").is_file())

    def test_top_resource_hogs_aggregates_ram_cpu_and_vram(self):
        procs = [
            {"name": "chrome.exe", "pid": 1, "ram_mb": 1200, "cpu_percent": 15},
            {"name": "chrome.exe", "pid": 2, "ram_mb": 800, "cpu_percent": 10},
            {"name": "Code.exe", "pid": 3, "ram_mb": 900, "cpu_percent": 5},
        ]
        gpus = [{"name": "ollama", "pid": 4, "vram_mb": 3400}]
        report = proactive.top_resource_hogs(limit=2, processes=procs, gpu_query=lambda: gpus)
        self.assertEqual(report["top_ram"][0]["name"].lower(), "chrome")
        self.assertEqual(report["top_ram"][0]["ram_mb"], 2000.0)
        self.assertIn("ollama", report["summary"])


class _FakeSerial:
    def __init__(self, port, baud):
        self.port, self.baud = port, baud
        self.is_open = True
        self.written = []
        self._incoming = []
        self._cond = threading.Condition()

    def push_incoming(self, obj):
        with self._cond:
            self._incoming.append((json.dumps(obj) + "\n").encode("utf-8"))
            self._cond.notify_all()

    def write(self, data):
        self.written.append(json.loads(data.decode("ascii").strip()))

    def flush(self):
        pass

    def readline(self):
        with self._cond:
            if not self._incoming and self.is_open:
                self._cond.wait(timeout=0.05)
            return self._incoming.pop(0) if self._incoming else b""

    def close(self):
        with self._cond:
            self.is_open = False
            self._cond.notify_all()


class Phase16HardwareTests(unittest.TestCase):
    def test_esp32_json_lines_protocol_ir_led_servo_relay_and_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_box = {}

            def factory(port, baud):
                s = _FakeSerial(port, baud)
                fake_box["ser"] = s
                return s

            seen_presence = []
            seen_env = []
            hw = hardware.HardwareBridge(
                port="COM9",
                ir_store=hardware.IRCodesStore(Path(tmp) / "ir_codes.json"),
                on_presence=seen_presence.append,
                on_env=seen_env.append,
                serial_factory=factory,
            )
            ok, _ = hw.connect()
            self.assertTrue(ok)
            try:
                ser = fake_box["ser"]
                # LED + OLED + Servo clamp
                self.assertTrue(hw.led_state("speaking", volume=0.7)[0])
                self.assertTrue(hw.oled_update("speaking", "Line 1", "Line 2")[0])
                ok_s, _ = hw.servo_move(pan=250, tilt=-20)
                self.assertTrue(ok_s)
                self.assertEqual((hw.pan, hw.tilt), (180, 0))

                # Relay safety blocklist
                self.assertFalse(hw.relay_set(1, True, name="front door lock")[0])
                self.assertFalse(hw.relay_set(1, True, name="space heater")[0])
                self.assertTrue(hw.relay_set(1, True, name="desk lamp")[0])

                # Incoming events
                hw.handle_line('{"event":"pong","fw":"epsilon-esp32-1.0"}')
                hw.handle_line('{"event":"presence","present":true}')
                hw.handle_line('{"event":"env","temp_c":27.4,"humidity":61.0}')
                self.assertEqual(hw.firmware, "epsilon-esp32-1.0")
                self.assertEqual(seen_presence, [True])
                self.assertEqual(seen_env[0]["temp_c"], 27.4)
                self.assertIn("27.4°C", hw.env_summary())

                # IR learn & send round-trip
                def feed_ir():
                    import time
                    time.sleep(0.05)
                    ser.push_incoming({"event": "ir_learned", "protocol": "NEC", "code": "0x20DF10EF", "bits": 32})

                t = threading.Thread(target=feed_ir, daemon=True)
                t.start()
                ok_l, msg_l = hw.ir_learn("aircon", "power", timeout=2.0)
                self.assertTrue(ok_l, msg_l)
                ok_send, msg_send = hw.ir_send("aircon", "power")
                self.assertTrue(ok_send, msg_send)
                self.assertTrue(any(w.get("cmd") == "ir_send" and w.get("code") == "0x20DF10EF" for w in ser.written))
            finally:
                hw.close()

    def test_esp32_firmware_sketch_exists(self):
        sketch = Path(__file__).resolve().parent.parent / "firmware" / "epsilon_esp32" / "epsilon_esp32.ino"
        self.assertTrue(sketch.is_file())
        body = sketch.read_text(encoding="utf-8")
        self.assertIn("115200", body)
        self.assertIn("ir_learn", body)
        self.assertIn("presence", body)


if __name__ == "__main__":
    unittest.main()
