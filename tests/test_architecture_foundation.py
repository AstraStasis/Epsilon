"""Unit tests for Architecture Foundation Upgrades + Cross-Phase Wiring & Invariants."""
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from epsilon import audio_service, win_host, world_state
from epsilon.actions import WindowsEnvironment, guest_blocked
from epsilon.agent import DOMAINS, GOOGLE_TOOLS
from epsilon.core import ROOT, Settings
from epsilon.memory import LongTermMemory


class WorldStateTests(unittest.TestCase):
    def test_provenance_ttl_subscribers_and_snapshot(self):
        now = [10.0]
        ws = world_state.WorldState(clock=lambda: now[0])
        seen = []
        ws.subscribe(lambda k, e: seen.append((k, e["value"], e["source"])))
        ws.update("foreground", {"app": "Code.exe", "title": "main.py"}, source="win32")
        ws.update("hardware_env", {"temp_c": 26.5}, source="esp32")
        self.assertEqual(len(seen), 2)

        snap = ws.snapshot(include_provenance=True)
        self.assertEqual(snap["foreground"]["app"], "Code.exe")
        self.assertEqual(snap["_provenance"]["hardware_env"]["source"], "esp32")

        now[0] = 30.0
        self.assertIsNone(ws.get("foreground", max_age_s=5.0))
        self.assertIsNotNone(ws.get("foreground", max_age_s=30.0))


class UnifiedTypedMemoryTests(unittest.TestCase):
    def test_typed_memory_fts_supersede_ttl_and_legacy_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem = LongTermMemory(Path(tmp) / "memory.db")
            try:
                id1 = mem.put_typed(
                    "user_fact", "The user prefers dark mode in editors",
                    entities=["dark mode"], source="conversation", now=100.0,
                )
                self.assertIsNotNone(id1)
                hits = mem.query_typed("dark mode", kind="user_fact", now=110.0)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["id"], id1)

                # Supersede replaces active record cleanly
                id2 = mem.supersede(id1, "The user prefers high-contrast dark themes", now=120.0)
                active = mem.query_typed("dark", kind="user_fact", now=130.0)
                self.assertEqual([h["id"] for h in active], [id2])
                self.assertEqual(active[0]["supersedes"], id1)

                # TTL expiration
                mem.put_typed("verified_knowledge", "Today weather is 29C", ttl_seconds=60.0, now=100.0)
                self.assertEqual(len(mem.query_typed("weather", kind="verified_knowledge", now=120.0)), 1)
                self.assertEqual(len(mem.query_typed("weather", kind="verified_knowledge", now=200.0)), 0)

                # Non-destructive legacy JSON import
                legacy = Path(tmp) / "legacy_memory.json"
                legacy.write_text(json.dumps(["The user works in Python", "The user drinks espresso"]), encoding="utf-8")
                self.assertEqual(mem.import_legacy_json(legacy), 2)
                self.assertEqual(mem.import_legacy_json(legacy), 0)  # idempotent
            finally:
                mem.close()


class AudioServiceTests(unittest.TestCase):
    def test_isolated_audio_service_control_handshake(self):
        def fake_worker(cfg, control_q, event_q):
            muted = False
            event_q.put({"type": "status", "state": "listening"})
            while True:
                try:
                    msg = control_q.get(timeout=0.5)
                except queue.Empty:
                    continue
                cmd = msg.get("cmd")
                if cmd == "stop":
                    event_q.put({"type": "status", "state": "stopped"})
                    return
                if cmd == "set_muted":
                    muted = bool(msg.get("muted"))
                    event_q.put({"type": "status", "state": "muted" if muted else "listening"})
                elif cmd == "ping":
                    event_q.put({"type": "pong", "muted": muted})

        svc = audio_service.AudioService(worker_target=fake_worker, use_threads=True).start()
        try:
            self.assertTrue(svc.running)
            svc.set_muted(True)
            self.assertTrue(svc.ping(timeout=1.5))
        finally:
            svc.stop()
        self.assertFalse(svc.running)


class WinHostTests(unittest.TestCase):
    def test_protocol_v1_rpc_and_automatic_fallback(self):
        def ok_transport(req):
            return {
                "protocol": 1, "id": req["id"], "ok": True, "message": "pong",
                "before": {"app": "Code"}, "after": {"app": "Code"}, "data": {"host": "EpsilonWinHost"},
            }

        client = win_host.WinHostClient(transport=ok_transport)
        self.assertTrue(client.health())
        res = client.call("foreground_window")
        self.assertTrue(res["ok"])
        self.assertFalse(res["fallback"])
        self.assertEqual(res["before"]["app"], "Code")

        # Unavailable host seamlessly falls back to Python
        def broken_transport(req):
            raise ConnectionError("pipe not running")

        fallback_client = win_host.WinHostClient(transport=broken_transport)
        self.assertFalse(fallback_client.health())
        out = fallback_client.call_or_fallback("foreground_window", {}, lambda: {"ok": True, "source": "python"})
        self.assertEqual(out["source"], "python")

    def test_csharp_winhost_project_files_exist(self):
        self.assertTrue((ROOT / "winhost" / "EpsilonWinHost.csproj").is_file())
        prog = ROOT / "winhost" / "Program.cs"
        self.assertTrue(prog.is_file())
        src = prog.read_text(encoding="utf-8")
        self.assertIn("epsilon-winhost", src)
        self.assertIn("ProtocolVersion = 1", src)


class CrossPhaseWiringAndInvariantsTests(unittest.TestCase):
    def test_every_domain_tool_resolves_and_guest_restrictions_apply(self):
        brain = Mock(config=Settings(), speaker="owner")
        env = WindowsEnvironment(brain)
        from epsilon import desktop
        from epsilon.storage import Reminders
        reminder_tools = {"set_reminder", "set_timer", "set_alarm", "timer_status", "cancel_timer"}
        for domain, names in DOMAINS.items():
            for name in names:
                if name in GOOGLE_TOOLS:
                    continue
                if name in reminder_tools:
                    self.assertTrue(callable(getattr(Reminders, "add" if name == "set_reminder" else name, None)))
                    continue
                fn = getattr(env, name, None) or desktop.AVAILABLE_TOOLS.get(name)
                self.assertTrue(callable(fn), f"Domain '{domain}' tool '{name}' is not wired")

        blocked = guest_blocked()
        for sensitive in ("look_at_camera", "arm_sentry", "hardware_relay", "organize_folder",
                          "log_expense", "add_journal_entry", "save_workflow", "mesh_command"):
            self.assertIn(sensitive, blocked)

    def test_example_config_loads_cleanly_and_lightweight_modules_stay_light(self):
        cfg = Settings.load(ROOT / "epsilon.example.json")
        self.assertTrue(cfg.hud_cards_enabled)
        self.assertEqual(cfg.persona_mode, "auto")

        # Verify epsilon.core and epsilon.runtime import zero heavy modules
        code = (
            "import sys, epsilon.core, epsilon.runtime; "
            "heavy = {'torch', 'faster_whisper', 'kokoro', 'pocket_tts', 'ollama', 'cv2', 'mediapipe', 'playwright', 'fastapi', 'uvicorn', 'tkinter'}; "
            "bad = sorted(heavy & set(sys.modules)); "
            "assert not bad, bad; print('OK')"
        )
        res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
