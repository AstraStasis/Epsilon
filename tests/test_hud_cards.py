"""Phase 14 HUD card overhaul: animation engine, dynamic sizing, renderer, and Phase 13-18 card wiring."""
import multiprocessing as mp
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock

from epsilon import hud_cards
from epsilon.core import Settings

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


def fake_measure(card, compact):
    """Deterministic sizes: compact pills are 150x38, full cards grow with their body and metrics."""
    if compact:
        return 150, 38
    return 240 + min(160, len(card.body) * 2), 90 + 28 * len(card.metrics)


class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t

    def step(self, mgr, seconds, frame=1 / 60):
        """Runs the manager at 60 FPS for `seconds`."""
        end = self.t + seconds
        while self.t < end - 1e-9:
            dt = min(frame, end - self.t)
            self.t += dt
            mgr.tick(dt, now=self.t)
        return mgr.cards


def settle(clock, mgr):
    return clock.step(mgr, hud_cards.ENTER_SEC + 0.05)


class HudEngineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.mgr = hud_cards.HudCardManager(clock=self.clock, measure=fake_measure)

    def test_enter_animation_beam_then_unfold_then_content(self):
        cid = self.mgr.push(kind="info", title="Hello", body="World")
        card = self.mgr.find(cid)
        self.clock.step(self.mgr, 0.06)
        self.assertGreater(card.reveal_x, 0.0)
        self.assertEqual(card.reveal_y, 0.0)          # beam first: no height yet
        self.assertEqual(card.content_alpha, 0.0)
        self.clock.step(self.mgr, 0.18)
        self.assertGreater(card.reveal_y, 0.3)        # then the panel unfolds
        self.assertLess(card.content_alpha, 0.5)      # text arrives last
        settle(self.clock, self.mgr)
        self.assertEqual(card.phase, "visible")
        self.assertEqual((card.reveal_x, card.reveal_y, card.content_alpha, card.offset_x), (1.0, 1.0, 1.0, 0.0))

    def test_exit_collapses_content_then_height_then_beam(self):
        cid = self.mgr.push(kind="info", title="Bye", body="Now")
        settle(self.clock, self.mgr)
        card = self.mgr.find(cid)
        self.mgr.dismiss(cid)
        self.clock.step(self.mgr, hud_cards.EXIT_SEC * 0.3)
        self.assertLess(card.content_alpha, 0.6)
        self.assertGreater(card.reveal_y, 0.8)
        self.clock.step(self.mgr, hud_cards.EXIT_SEC * 0.5)
        self.assertLess(card.reveal_y, 0.3)
        self.clock.step(self.mgr, hud_cards.EXIT_SEC * 0.3)
        self.assertIsNone(self.mgr.find(cid))

    def test_dynamic_size_comes_from_measure_and_morphs_on_update(self):
        cid = self.mgr.push(kind="info", title="Note", body="short", card_id="note")
        card = self.mgr.find(cid)
        self.assertEqual((card.w, card.h), (250.0, 90.0))   # snapped on first show, no growing from zero
        settle(self.clock, self.mgr)
        self.mgr.push(kind="info", title="Note", body="a much longer body " * 4, card_id="note")
        self.assertEqual(card.version, 1)
        self.assertEqual(card.target_w, 390)
        self.clock.step(self.mgr, 0.05)
        self.assertGreater(card.w, 250.0)                   # spring morph is under way...
        self.assertLess(card.w, 390.0)
        self.clock.step(self.mgr, 0.8)
        self.assertAlmostEqual(card.w, 390.0, places=1)     # ...and settles on the new size
        self.assertEqual(len(self.mgr.cards), 1)            # same card updated in place

    def test_countdown_goes_compact_expands_on_hover_and_finishes(self):
        cid = self.mgr.push(kind="timer", title="Timer", body="Tea", countdown_s=10, ttl=4, card_id="timer:tea",
                            compact_after=2)
        card = self.mgr.find(cid)
        settle(self.clock, self.mgr)
        self.clock.step(self.mgr, 2.1)
        self.assertTrue(card.compact)
        self.clock.step(self.mgr, 0.8)
        self.assertEqual((round(card.w), round(card.h)), (150, 38))      # morphed down to a pill
        self.mgr.set_hovered(cid, True)
        self.clock.step(self.mgr, 0.8)
        self.assertGreater(card.h, 80)                                    # hover expands it again
        self.mgr.set_hovered(cid, False)
        self.clock.step(self.mgr, 8.0)
        self.assertTrue(card.finished)                                    # countdown kept running while hovered
        self.assertFalse(card.compact)
        self.assertEqual(card.clock_text, "00:00")
        self.assertGreater(card.flash, 0.0)
        self.clock.step(self.mgr, 4.5)                                    # lingers for its ttl, then leaves
        self.assertIsNone(self.mgr.find(cid))

    def test_count_up_card_is_persistent_until_dismissed(self):
        cid = self.mgr.push(kind="record", title="Recorder", count_up=True, card_id="recorder", ttl=2)
        self.clock.step(self.mgr, 30.0, frame=0.1)
        card = self.mgr.find(cid)
        self.assertIsNotNone(card)
        self.assertEqual(card.clock_text, "00:30")
        self.assertTrue(card.compact)
        self.mgr.dismiss("recorder")
        self.clock.step(self.mgr, hud_cards.EXIT_SEC + 0.05)
        self.assertIsNone(self.mgr.find(cid))

    def test_prefix_dismiss_and_eviction_keeps_pins(self):
        self.mgr.push(kind="timer", title="Timer", body="a", countdown_s=60, card_id="timer:a")
        self.mgr.push(kind="timer", title="Timer", body="b", countdown_s=60, card_id="timer:b")
        for i in range(4):
            self.mgr.push(kind="info", title=f"N{i}", body=str(i))
        live = [c for c in self.mgr.cards if c.phase in ("entering", "visible")]
        self.assertEqual(len(live), hud_cards.MAX_VISIBLE_CARDS)
        self.assertTrue(all(any(c.card_id == t for c in live) for t in ("timer:a", "timer:b")))  # pins survive
        self.mgr.dismiss("timer:*")
        self.assertTrue(all(c.phase == "exiting" for c in self.mgr.cards if c.card_id.startswith("timer:")))

    def test_stack_order_and_spring_reflow(self):
        old = self.mgr.push(kind="info", title="Old", body="x")
        settle(self.clock, self.mgr)
        pin = self.mgr.push(kind="timer", title="T", body="t", countdown_s=99, card_id="timer:t")
        new = self.mgr.push(kind="info", title="New", body="y")
        self.assertEqual([c.card_id for c in self.mgr._ordered("main")], [pin, new, old])
        old_card = self.mgr.find(old)
        start_y = old_card.y_pos
        self.clock.step(self.mgr, 0.1)
        self.assertGreater(old_card.y_pos, start_y)          # pushed down smoothly, not teleported
        self.clock.step(self.mgr, 1.5)
        self.assertAlmostEqual(old_card.y_pos, old_card.target_y, places=1)

    def test_duplicate_transient_card_refreshes_instead_of_stacking(self):
        a = self.mgr.push(kind="info", title="Saved", body="Done")
        self.clock.step(self.mgr, 1.0)
        b = self.mgr.push(kind="info", title="Saved", body="Done")
        self.assertEqual(a, b)
        self.assertEqual(len(self.mgr.cards), 1)

    def test_click_opens_copies_or_dismisses(self):
        link = self.mgr.push(kind="source", title="Src", body="b", url="https://example.com/a")
        copy = self.mgr.push(kind="code", title="Code", body="x = 1", copy_text="x = 1")
        plain = self.mgr.push(kind="info", title="Plain", body="p")
        settle(self.clock, self.mgr)
        self.assertEqual(self.mgr.click(link), {"open": "https://example.com/a"})
        self.assertEqual(self.mgr.find(link).phase, "exiting")
        self.assertEqual(self.mgr.click(copy), {"copy": "x = 1"})
        self.assertEqual(self.mgr.find(copy).phase, "visible")           # stays to show COPIED
        self.assertEqual(self.mgr.click(plain), {"dismiss": plain})
        self.assertEqual(self.mgr.click("missing"), {})

    def test_hover_pauses_ttl_and_long_text_gets_reading_time(self):
        cid = self.mgr.push(kind="info", title="Read", body="word " * 60, ttl=3)
        card = self.mgr.find(cid)
        self.assertGreater(card.ttl, 15)
        settle(self.clock, self.mgr)
        self.mgr.set_hovered(cid, True)
        before = card.remaining
        self.clock.step(self.mgr, 2.0)
        self.assertEqual(card.remaining, before)
        self.assertGreater(card.glow, 0.9)

    def test_card_sanitizes_text_urls_metrics_and_glyphs(self):
        card = hud_cards.HudCard("c", "caption", "Interpreter · EN -> TL", "a\x00b\n\nc", url="javascript:x",
                                 metrics=[("ram", 1.7, "9 GB"), ("bad", "x", ""), {"label": "gpu", "fraction": 0.5}])
        self.assertEqual(card.title, "INTERPRETER · EN › TL")
        self.assertEqual(card.body, "a b\n\nc")
        self.assertEqual(card.url, "")
        self.assertEqual(card.metrics, [("ram", 1.0, "9 GB"), ("gpu", 0.5, "")])
        self.assertEqual(card.lane, "caption")
        code = hud_cards.HudCard("k", "code", "Code", "def f():\n\treturn 1")
        self.assertEqual(code.body, "def f():\n    return 1")      # indentation survives

    def test_card_payload_normalizes_worker_payloads(self):
        out = hud_cards.card_payload({"title": "W", "body": "", "category": "weather", "duration_s": 6,
                                      "countdown_s": None, "hero": "31°", "rogue": "dropped", "card_id": ""})
        self.assertEqual(out["kind"], "weather")
        self.assertEqual(out["ttl"], 6.0)
        self.assertEqual(out["countdown_s"], 0.0)
        self.assertEqual(out["hero"], "31°")
        self.assertNotIn("rogue", out)
        self.assertNotIn("card_id", out)
        cid = self.mgr.push(**out)
        self.assertEqual(self.mgr.find(cid).hero, "31°")

    def test_spring_and_clock_helpers(self):
        pos, vel = 0.0, 0.0
        for _ in range(120):
            pos, vel = hud_cards.spring_step(pos, vel, 100.0, 1 / 60, *hud_cards.STACK_SPRING)
        self.assertEqual((pos, vel), (100.0, 0.0))
        self.assertEqual(hud_cards.format_clock(3725), "1:02:05")
        self.assertEqual(hud_cards.format_clock(0.2), "00:01")


@unittest.skipUnless(HAVE_PIL, "Pillow not installed")
class HudRendererTests(unittest.TestCase):
    def setUp(self):
        self.r = hud_cards.CardRenderer(1.0)

    def card(self, **kw):
        kw.setdefault("card_id", "c")
        kw.setdefault("kind", "info")
        kw.setdefault("title", "Title")
        kw.setdefault("body", "")
        return hud_cards.HudCard(**kw)

    def test_width_follows_content_and_wraps_balanced(self):
        short = self.r.layout(self.card(body="Saved."), False)
        long = self.r.layout(self.card(body="TCP opens a connection with a three-way handshake: SYN, SYN-ACK, "
                                            "then ACK, after which both sides can send data."), False)
        self.assertEqual(short["w"], hud_cards.MIN_W)
        self.assertGreater(long["w"], short["w"])
        self.assertLessEqual(long["w"], hud_cards.MAX_W)
        lines = long["body"]["lines"]
        self.assertGreater(len(lines), 1)
        widths = [self.r.font("body").getlength(line) for line in lines]
        self.assertGreater(min(widths) / max(widths), 0.5)     # balanced, no one-word orphan line
        self.assertGreater(long["h"], short["h"])

    def test_kind_layouts(self):
        timer = self.r.layout(self.card(kind="timer", body="Tea", countdown_s=300), False)
        self.assertIn("ring", timer)
        self.assertTrue(timer["hero"]["clock"])
        self.assertFalse(timer["bar"])
        metrics = self.r.layout(self.card(kind="system", metrics=[("a", 0.2, "1 GB"), ("b", 0.5, "2 GB")]), False)
        self.assertEqual(len(metrics["metrics"]), 2)
        caption = self.r.layout(self.card(kind="caption", body="Nasaan ang istasyon ng tren?"), False)
        self.assertGreaterEqual(caption["w"], hud_cards.CAPTION_MIN_W)
        pill = self.r.layout(self.card(kind="timer", body="Tea", countdown_s=300), True)
        self.assertEqual(pill["h"], hud_cards.COMPACT_H)
        self.assertLess(pill["w"], timer["w"])

    def test_code_wrap_keeps_indentation(self):
        lines = self.r.wrap("def f():\n    return 1", "mono", 400)
        self.assertEqual(lines, ["def f():", "    return 1"])
        wrapped = self.r.wrap("    " + "x" * 200, "mono", 120)
        self.assertTrue(all(line.startswith("    ") for line in wrapped))
        self.assertEqual(len(wrapped), hud_cards.MAX_LINES)
        self.assertTrue(wrapped[-1].endswith("…"))

    def test_frames_have_glow_margin_and_animate(self):
        clock = Clock(0.0)
        mgr = hud_cards.HudCardManager(clock=clock, measure=self.r.measure)
        cid = mgr.push(kind="source", title="Src", body="Body text", url="https://example.com")
        card = mgr.find(cid)
        clock.step(mgr, 0.05)
        early = self.r.frame(card, clock.t)
        self.assertEqual(early.size, (int(card.w) + 2 * self.r.g, int(card.h) + 2 * self.r.g))
        settle(clock, mgr)
        full = self.r.frame(card, clock.t)
        alpha_early = sum(early.getchannel("A").tobytes())
        alpha_full = sum(full.getchannel("A").tobytes())
        self.assertLess(alpha_early, alpha_full * 0.3)   # beam stage is mostly transparent
        self.assertEqual(full.getpixel((0, 0))[3], 0)    # chamfered/glow corner stays see-through


class HudWiringTests(unittest.TestCase):
    def brain(self):
        from epsilon.brain import Brain
        b = Brain.__new__(Brain)
        b.config = SimpleNamespace(hud_cards_enabled=True, hud_card_duration_s=8.0)
        b.turn, b.epoch, b.speaker = 1, mp.Value("i", 1), "owner"
        b.emit = Mock()
        self.said = []
        b._say = lambda text, tool=None: self.said.append(text)
        return b

    def test_show_and_hide_hud_card_emit_rich_payloads(self):
        b = self.brain()
        b.show_hud_card("Weather", "", category="weather", hero="31°", metrics=[("a", 0.1, "x")], card_id="w",
                        bogus="dropped")
        kind, _, payload = b.emit.call_args[0]
        self.assertEqual(kind, "hud_card")
        self.assertEqual((payload["hero"], payload["card_id"], payload["category"]), ("31°", "w", "weather"))
        self.assertNotIn("bogus", payload)
        b.hide_hud_card("timer:*")
        self.assertEqual(b.emit.call_args[0], ("hud_dismiss", 1, "timer:*"))

    def test_interpreter_mode_translates_captions_and_stops(self):
        b = self.brain()
        b._tokens = lambda messages, limit=None: iter(["Nasaan ", "ang tren?"])
        self.assertFalse(b._interpreter_command("what time is it"))           # off: nothing intercepted
        self.assertTrue(b._interpreter_command("interpreter mode English and Tagalog"))
        title = b.emit.call_args[0][2]["title"]
        self.assertEqual(title, "Interpreter · EN ⇄ TL")
        self.assertTrue(b._interpreter_command("Where is the train?"))
        payload = b.emit.call_args[0][2]
        self.assertEqual((payload["category"], payload["body"], payload["subtitle"]),
                         ("caption", "Nasaan ang tren?", "Where is the train?"))
        self.assertEqual(self.said[-1], "Nasaan ang tren?")
        self.assertTrue(b._interpreter_command("stop interpreter mode"))
        self.assertEqual(b.emit.call_args[0], ("hud_dismiss", 1, "caption"))
        self.assertFalse(b._interpreter_command("hello"))

    def test_park_cleanup_releases_camera_and_interpreter(self):
        from epsilon.translator import Interpreter
        from epsilon.worker import park_cleanup
        env = MagicMock()
        env._live_camera.active = True
        interp = Interpreter()
        interp.start("English", "Japanese")
        brain = SimpleNamespace(agent=SimpleNamespace(environment=env), _interpreter=interp)
        park_cleanup(brain)
        env.close_live_camera.assert_called_once()
        self.assertFalse(interp.active)

    def test_live_camera_reports_close_so_its_card_leaves(self):
        from epsilon import camera
        cap = MagicMock()
        cap.isOpened.return_value = True
        cap.read.return_value = (False, None)
        closed = Mock()
        session = camera.LiveCameraSession(hud_overlay=False, capture_factory=lambda index: cap, on_closed=closed)
        session.start()
        session.stop()
        closed.assert_called_once()
        cap.release.assert_called_once()
        # A camera that never opens must also report closing, or its card would stay up forever.
        dead = MagicMock()
        dead.isOpened.return_value = False
        failed = Mock()
        broken = camera.LiveCameraSession(hud_overlay=False, capture_factory=lambda index: dead, on_closed=failed)
        broken.start()
        broken._thread.join(timeout=2)
        failed.assert_called_once()

    def test_action_card_builders(self):
        from epsilon import actions
        weather = actions._weather_card({"temp": 30.6, "sky": "light rain", "high": 33, "low": 26.4, "rain_chance": 70})
        self.assertEqual(weather, {"hero": "31°", "subtitle": "Light rain", "footer": "H 33° · L 26° · Rain 70%",
                                   "icon": "cloud"})
        rows = actions._resource_metrics({"top_ram": [{"name": "chrome", "ram_mb": 2048.0}],
                                          "top_gpu": [{"name": "ollama", "vram_mb": 4096.0}],
                                          "top_cpu": [{"name": "code", "cpu_percent": 0.0}]})
        self.assertEqual([r[0] for r in rows], ["chrome", "ollama · VRAM"])
        self.assertEqual(rows[1][1:], (0.5, "4.0 GB"))
        cats = actions._category_metrics({"food": 300.0, "coffee": 100.0})
        self.assertEqual(cats[0], ("food", 0.75, "300"))
        self.assertEqual(actions._money_total({"PHP": 400.0}), "400 PHP")

    def test_settings_validate_card_position(self):
        self.assertEqual(Settings().hud_card_position, "top_right")
        self.assertEqual(self._load({"hud_card_position": "bottom_left"}).hud_card_position, "bottom_left")
        with self.assertRaises(ValueError):
            self._load({"hud_card_position": "middle"})

    def _load(self, data):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "epsilon.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return Settings.load(path)


if __name__ == "__main__":
    unittest.main()
