"""Unit tests for Phase 17 (Control Center, Study, Sentry) and Phase 18 (Workflows, Tools, Plugins, Mesh)."""
from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock

import numpy as np

from epsilon import (
    browser_cdp,
    diagrams,
    expenses,
    journal,
    media_tools,
    mesh,
    notifications,
    persona,
    plugin_loader,
    recorder,
    sentry,
    workflows,
    workspaces,
    youtube_summary,
)
from epsilon.bridge import Bridge, PairingCodes
from epsilon.core import Settings
from epsilon.soundscapes import SoundscapePlayer, generate_chunk


class Phase17Tests(unittest.TestCase):
    def test_youtube_id_transcript_and_timestamp_jump(self):
        self.assertEqual(youtube_summary.extract_video_id("https://youtu.be/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(youtube_summary.extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s"), "dQw4w9WgXcQ")
        self.assertEqual(youtube_summary.extract_video_id("https://www.youtube.com/shorts/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(youtube_summary.extract_video_id("https://example.com/nope"), "")

        fake_html = '<title>Algorithms Lecture - YouTube</title>"captionTracks":[{"baseUrl":"https://captions.local/x","languageCode":"en"}]'
        fake_xml = (
            '<transcript>'
            '<text start="12.0" dur="4.0">Today we discuss binary search trees.</text>'
            '<text start="85.5" dur="5.0">Dynamic programming uses memoization to avoid recomputing subproblems.</text>'
            '</transcript>'
        )

        def fake_get(url):
            return fake_html if "watch?v=" in url else fake_xml

        ok, data = youtube_summary.fetch_transcript("https://youtu.be/dQw4w9WgXcQ", fetcher=fake_get)
        self.assertTrue(ok, data)
        self.assertEqual(data["title"], "Algorithms Lecture")
        hit = youtube_summary.find_timestamp(data["segments"], "dynamic programming memoization", video_id=data["video_id"])
        self.assertIsNotNone(hit)
        self.assertEqual(hit["seconds"], 85)
        self.assertEqual(hit["timestamp"], "1:25")
        self.assertIn("&t=85s", hit["url"])

    def test_tab_workspaces_crud_and_url_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = workspaces.TabWorkspaces(db_path=Path(tmp) / "m.db")
            ok, _ = ws.save("Thesis", ["https://arxiv.org", "javascript:alert(1)", "example.com/paper"])
            self.assertTrue(ok)
            saved = ws.get("thesis")
            self.assertEqual(saved["urls"], ["https://arxiv.org", "https://example.com/paper"])
            opened = []
            ok, msg = ws.restore("thesis", opener=opened.append)
            self.assertTrue(ok, msg)
            self.assertEqual(len(opened), 2)
            self.assertEqual(len(ws.list_all()), 1)
            self.assertTrue(ws.delete("thesis")[0])

    def test_screen_recorder_nvenc_and_fallback_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = MagicMock()
            proc.poll.return_value = None
            proc.stdin = MagicMock()
            rec = recorder.ScreenRecorder(
                output_dir=Path(tmp),
                popen=Mock(return_value=proc),
                which=lambda exe: "ffmpeg.exe",
                nvenc_probe=lambda exe: True,
            )
            ok, msg = rec.start_recording("demo")
            self.assertTrue(ok, msg)
            self.assertTrue(rec.recording)
            args = rec._popen.call_args.args[0]
            self.assertIn("h264_nvenc", args)
            ok, msg = rec.stop_recording()
            self.assertTrue(ok, msg)
            proc.stdin.write.assert_called_with(b"q\n")

            args_cpu = recorder.build_ffmpeg_args("out.mp4", use_nvenc=False, duration=15)
            self.assertIn("libx264", args_cpu)
            self.assertIn("15.0", args_cpu)

    def test_notifications_sanitization_and_vip_filter(self):
        raw = [
            {"id": 1, "app": "Discord", "title": "Alex\nDM", "body": "Meeting starts at 3"},
            {"id": 2, "app": "Promo", "title": "Flash sale", "body": "50% off"},
        ]
        ok, items = notifications.recent_notifications(fetcher=lambda lim: raw)
        self.assertTrue(ok)
        self.assertEqual(items[0]["title"], "Alex DM")
        vips = notifications.filter_vip(items, ["Alex", "Mom"])
        self.assertEqual(len(vips), 1)
        self.assertIn("Discord", notifications.summarize_notifications(vips))

    def test_sentry_mode_usb_input_and_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "sentry.log"
            alerts = []
            usb = [["D:\\"]]
            idle = [20.0]
            mode = sentry.SentryMode(
                log_path=log_path,
                on_alert=alerts.append,
                idle_fn=lambda: idle[0],
                usb_fn=lambda: usb[0],
                grace_s=5.0,
                cooldown_s=30.0,
            )
            mode.arm(now=0.0)
            self.assertEqual(mode.poll(now=2.0), [])  # inside grace
            self.assertEqual(mode.poll(now=6.0), [])  # records idle >= 10s
            usb[0] = ["D:\\", "E:\\"]
            idle[0] = 0.5
            fired = mode.poll(now=8.0)
            kinds = {e["kind"] for e in fired}
            self.assertEqual(kinds, {"usb", "input"})
            self.assertEqual(len(alerts), 2)
            self.assertTrue(log_path.is_file())
            self.assertTrue(mode.disarm()[0])

    def test_local_svg_diagram_generation(self):
        nodes, edges = diagrams.parse_mermaid_flowchart("A[Mic Input] --> B[Whisper STT]\nB -- text --> C[Ollama LLM]")
        self.assertEqual(len(nodes), 3)
        self.assertEqual(len(edges), 2)
        svg = diagrams.render_flowchart_svg("Voice Pipeline", nodes, edges)
        self.assertIn("<svg", svg)
        self.assertIn("Whisper STT", svg)
        with tempfile.TemporaryDirectory() as tmp:
            saved = diagrams.save_diagram(svg, "Voice Pipeline", output_dir=Path(tmp))
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.suffix, ".svg")

    def test_self_healing_coding_loop_repairs_runtime_error(self):
        from epsilon.actions import WindowsEnvironment
        from epsilon.agent import Result
        import multiprocessing as mp

        with tempfile.TemporaryDirectory() as tmp:
            brain = Mock()
            brain.epoch = mp.get_context("spawn").Value("i", 1)
            brain.turn = 1
            brain.speaker = "owner"
            responses = [
                json.dumps({"files": [{"path": "app.py", "content": "print(1 / 0)\n"}], "entry": "app.py"}),
                json.dumps({"code": "print('fixed')\n", "summary": "Replaced division by zero with safe output"}),
            ]
            brain._tokens = Mock(side_effect=lambda *a, **k: iter([responses.pop(0)]))
            env = WindowsEnvironment(brain)
            env.agent = Mock(state={}, save=Mock())
            runs = [
                Result(False, "ZeroDivisionError", False, {"stderr": "ZeroDivisionError: division by zero"}),
                Result(True, "Ran app.py.", True),
            ]
            env.run_file = Mock(side_effect=lambda p: runs.pop(0))

            res = env.create_and_run_program("demo script", folder=str(Path(tmp) / "proj"), run=True)
            self.assertTrue(res.ok, res.message)
            self.assertIn("Auto-fixed", res.message)
            self.assertTrue((Path(tmp) / "proj" / "app.py.prev").is_file())
            self.assertIn("fixed", (Path(tmp) / "proj" / "app.py").read_text(encoding="utf-8"))

    def test_control_center_dashboard_csp_and_bearer_auth(self):
        from fastapi.testclient import TestClient

        token = "c" * 43
        handler = MagicMock()
        handler.control_overview.return_value = {"mode": "standby", "state": "sleep", "metrics": {"ram_percent": 40}}
        handler.on_sentry_toggle.return_value = True
        with tempfile.TemporaryDirectory() as tmp:
            br = Bridge(Settings(), handler, token=token, pairing=PairingCodes(Path(tmp) / "p.json"))
            with TestClient(br.app()) as client:
                dash = client.get("/dashboard")
                self.assertEqual(dash.status_code, 200)
                self.assertNotIn("<script>", dash.text)
                self.assertNotIn("<style>", dash.text)
                self.assertEqual(client.get("/dashboard.js").status_code, 200)
                self.assertEqual(client.get("/dashboard.css").status_code, 200)
                # Auth enforced
                self.assertEqual(client.get("/api/control/overview").status_code, 401)
                hdrs = {"Authorization": f"Bearer {token}"}
                ov = client.get("/api/control/overview", headers=hdrs)
                self.assertEqual(ov.status_code, 200)
                self.assertEqual(ov.json()["metrics"]["ram_percent"], 40)
                act = client.post("/api/control/action", json={"action": "sentry_toggle"}, headers=hdrs)
                self.assertEqual(act.status_code, 200)
                self.assertTrue(act.json()["armed"])
                cmd = client.post("/api/control/command", json={"text": "what time is it"}, headers=hdrs)
                self.assertEqual(cmd.status_code, 200)
                handler.on_text.assert_called_with("what time is it")


class Phase18Tests(unittest.TestCase):
    def test_workflows_record_redact_secrets_and_substitute_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            wm = workflows.WorkflowManager(path=Path(tmp) / "workflows.json")
            wm.start_recording("upload report")
            wm.record_step("open_application", {"app_name": "browser"}, "Open {site}")
            wm.record_step("send_email", {"token": "sk-ABCDEF1234567890abcdef"}, "Send {file}")
            ok, msg = wm.stop_and_save()
            self.assertTrue(ok, msg)
            saved = wm.get("upload report")
            self.assertEqual(saved["steps"][1]["args"]["token"], "[REDACTED]")
            self.assertTrue(saved["requires_confirmation"])
            ok_miss, _ = wm.render_steps("upload report", params={"site": "portal"})
            self.assertFalse(ok_miss)
            ok_ren, payload = wm.render_steps("upload report", params={"site": "portal", "file": "report.pdf"})
            self.assertTrue(ok_ren)
            self.assertEqual(payload["steps"][0]["instruction"], "Open portal")

    def test_browser_cdp_dom_table_and_confirmation_guard(self):
        fake_page = MagicMock()
        fake_page.title.return_value = "Pricing"
        fake_page.url = "https://example.com/pricing"
        fake_page.inner_text.return_value = "Plan A  $10\nPlan B  $20"
        fake_page.evaluate.return_value = [[["Plan", "Price"], ["A", "10"], ["B", "20"]]]
        with tempfile.TemporaryDirectory() as tmp:
            cdp = browser_cdp.BrowserCDP(export_dir=Path(tmp), pages_provider=lambda: [fake_page])
            ok, dom = cdp.read_dom()
            self.assertTrue(ok)
            self.assertTrue(dom["untrusted"])
            ok, csv_info = cdp.extract_table_csv(name="plans")
            self.assertTrue(ok, csv_info)
            self.assertTrue(Path(csv_info["path"]).is_file())
            # Submit requires explicit confirmation
            ok_blk, msg = cdp.fill_form({"#email": "a@b.com"}, submit_selector="#pay-btn", confirmed=False)
            self.assertFalse(ok_blk)
            self.assertIn("confirmation", msg.lower())
            ok_go, info = cdp.fill_form({"#email": "a@b.com"}, submit_selector="#pay-btn", confirmed=True)
            self.assertTrue(ok_go)
            self.assertTrue(info["submitted"])

    def test_media_tools_pdf_image_and_srt(self):
        from PIL import Image
        from pypdf import PdfWriter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create two 1-page PDFs and test merge + split
            p1, p2 = root / "a.pdf", root / "b.pdf"
            for p in (p1, p2):
                w = PdfWriter()
                w.add_blank_page(width=200, height=200)
                with p.open("wb") as fh:
                    w.write(fh)
            merged = root / "merged.pdf"
            self.assertTrue(media_tools.merge_pdfs([p1, p2], merged)[0])
            split_out = root / "page2.pdf"
            self.assertTrue(media_tools.split_pdf(merged, "2", split_out)[0])
            self.assertTrue(split_out.is_file())

            # Image conversion PNG -> WEBP
            img_path = root / "sample.png"
            Image.new("RGB", (32, 32), color=(10, 20, 30)).save(img_path)
            ok_img, _ = media_tools.convert_images(img_path, target_format="webp")
            self.assertTrue(ok_img)
            self.assertTrue((root / "sample.webp").is_file())

            # Audio -> SRT with mocked transcriber
            fake_audio = root / "clip.wav"
            fake_audio.write_bytes(b"RIFF")
            ok_srt, info = media_tools.transcribe_audio_to_srt(
                fake_audio,
                transcriber=lambda p: [{"start": 0.5, "end": 2.25, "text": "Hello world"}],
            )
            self.assertTrue(ok_srt)
            srt_text = Path(info["srt"]).read_text(encoding="utf-8")
            self.assertIn("00:00:00,500 --> 00:00:02,250", srt_text)

    def test_expenses_ledger_parse_summary_and_csv(self):
        parsed = expenses.parse_expense("Log 180 pesos for iced coffee")
        self.assertEqual((parsed["amount"], parsed["currency"], parsed["category"]), (180.0, "PHP", "food"))
        with tempfile.TemporaryDirectory() as tmp:
            ledger = expenses.ExpenseLedger(db_path=Path(tmp) / "m.db")
            self.assertTrue(ledger.log_utterance("Log 180 pesos for coffee")[0])
            self.assertTrue(ledger.log_utterance("Spent 420 pesos on groceries")[0])
            res = ledger.summary(period="all")
            self.assertEqual(res["totals"]["PHP"], 600.0)
            csv_path = Path(tmp) / "expenses.csv"
            self.assertTrue(ledger.export_csv(csv_path)[0])
            self.assertIn("coffee", csv_path.read_text(encoding="utf-8"))

    def test_procedural_soundscapes_and_player(self):
        rng = np.random.default_rng(42)
        for kind in ("rain", "brown", "fireplace", "cafe"):
            buf = generate_chunk(kind, 1024, rng=rng)
            self.assertEqual(buf.shape, (1024,))
            self.assertTrue(np.all(np.isfinite(buf)))
            self.assertLessEqual(float(np.max(np.abs(buf))), 1.0)
        fake_stream = MagicMock()
        player = SoundscapePlayer(stream_factory=lambda sr, cb: fake_stream)
        self.assertTrue(player.play("rain", volume=0.3)[0])
        self.assertTrue(player.active)
        player.duck(0.2)
        player.restore()
        self.assertTrue(player.stop()[0])
        fake_stream.stop.assert_called_once()

    def test_journal_and_habit_streaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = journal.JournalStore(db_path=Path(tmp) / "m.db")
            self.assertTrue(store.add_entry("Finished all unit tests today.", mood="focused")[0])
            self.assertEqual(len(store.recent_entries()), 1)
            store.log_habit("Workout", day=date(2026, 12, 10))
            store.log_habit("Workout", day=date(2026, 12, 11))
            store.log_habit("Workout", day=date(2026, 12, 12))
            self.assertEqual(store.streak("workout", today=date(2026, 12, 12)), 3)
            summary = store.weekly_summary(today=date(2026, 12, 12))
            self.assertEqual(summary["entries"], 1)

    def test_plugin_loader_discovers_and_isolates_broken_plugins(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            (pdir / "good.py").write_text(
                "from epsilon.plugin_loader import epsilon_tool\n"
                "@epsilon_tool(domain='files', description='Echo text.')\n"
                "def echo_custom(text: str = 'hi'):\n"
                "    return True, f'echo:{text}'\n",
                encoding="utf-8",
            )
            (pdir / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
            reg = plugin_loader.PluginRegistry(plugins_dir=pdir)
            tools = reg.load_all(reserved_names={"open_path"})
            self.assertIn("echo_custom", tools)
            self.assertEqual(len(reg.errors), 1)
            self.assertEqual(reg.call("echo_custom", text="ok"), (True, "echo:ok"))

    def test_mesh_wol_packet_and_peer_calls(self):
        pkt = mesh.build_magic_packet("AA:BB:CC:DD:EE:FF")
        self.assertEqual(len(pkt), 102)
        self.assertTrue(pkt.startswith(b"\xff" * 6))
        fake_sock = MagicMock()
        ok, _ = mesh.send_wol("AA:BB:CC:DD:EE:FF", socket_factory=lambda *a: fake_sock)
        self.assertTrue(ok)
        fake_sock.sendto.assert_called_once()

        with tempfile.TemporaryDirectory() as tmp:
            opener = Mock(return_value=(200, {"ok": True}))
            reg = mesh.MeshRegistry(path=Path(tmp) / "mesh.json", http_opener=opener)
            self.assertTrue(reg.register("laptop", "http://100.64.0.2:47864", token="tok", mac="11:22:33:44:55:66")[0])
            self.assertTrue(reg.wake_peer("laptop", socket_factory=lambda *a: fake_sock)[0])
            self.assertTrue(reg.peer_command("laptop", "pause music")[0])
            self.assertIn("/api/control/command", opener.call_args.args[0])

    def test_adaptive_persona_modes(self):
        self.assertEqual(persona.effective_persona("work", now=datetime(2026, 12, 12, 14, 0)), "work")
        self.assertEqual(persona.effective_persona("tutor", now=datetime(2026, 12, 12, 14, 0)), "tutor")
        self.assertEqual(persona.effective_persona("auto", now=datetime(2026, 12, 12, 14, 0)), "normal")
        self.assertEqual(persona.effective_persona("auto", now=datetime(2026, 12, 12, 23, 30)), "late_night")
        self.assertIn("Work mode", persona.persona_instruction("work"))
        self.assertIn("Late-night", persona.persona_instruction("auto", now=datetime(2026, 12, 12, 23, 30)))


if __name__ == "__main__":
    unittest.main()
