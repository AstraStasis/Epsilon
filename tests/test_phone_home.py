"""Phase 7: phone bridge (auth, pairing, protocol), device hopping and smart home. No network, no microphone."""
import json
import queue
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, Mock

from epsilon import bridge as bridge_module
from epsilon import smart_home
from epsilon.bridge import Bridge, PairingCodes, load_token, pairing_url, token_ok
from epsilon.core import Settings
from epsilon.runtime import Supervisor
from epsilon.smart_home import HomeError, SmartHome, match, normalize_action, plan, private_url

TOKEN = "t" * 43


class Recorder:
    """Bridge handler that records every callback."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if not name.startswith("on_"):
            raise AttributeError(name)
        return lambda *args: self.calls.append((name, *args))

    def wait_for(self, name, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = [c for c in self.calls if c[0] == name]
            if found:
                return found
            time.sleep(0.01)
        return []


def wait_until(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


class BridgeServerTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.folder = tempfile.TemporaryDirectory()
        self.pairing = PairingCodes(Path(self.folder.name) / "pair.json")
        self.handler = Recorder()
        self.bridge = Bridge(Settings(), self.handler, token=TOKEN, pairing=self.pairing)
        client = TestClient(self.bridge.app())
        self.client = client.__enter__()  # one event loop shared by every socket of the test
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(client.__exit__, None, None, None)  # cleanups run last-in first-out: sockets close first

    def _connect(self):
        socket = self.client.websocket_connect("/ws")
        ws = socket.__enter__()
        self.addCleanup(socket.__exit__, None, None, None)
        ws.send_json({"type": "auth", "token": TOKEN})
        self.assertEqual(ws.receive_json()["type"], "hello")
        return ws

    def _rejected(self, first):
        from starlette.websockets import WebSocketDisconnect
        with self.client.websocket_connect("/ws") as ws:
            if isinstance(first, bytes):
                ws.send_bytes(first)
            else:
                ws.send_text(first)
            with self.assertRaises(WebSocketDisconnect) as caught:
                ws.receive_text()
        self.assertEqual(caught.exception.code, 4401)
        self.assertFalse(self.bridge.connected)
        self.assertEqual(self.handler.calls, [])

    def test_wrong_token_is_rejected(self):
        self._rejected(json.dumps({"type": "auth", "token": "x" * 43}))

    def test_anything_but_auth_first_is_rejected(self):
        self._rejected(json.dumps({"type": "text", "text": "open notepad", "token": TOKEN}))
        self._rejected("not json")
        self._rejected(b"\x00\x01")
        self._rejected(json.dumps({"type": "auth"}))

    def test_valid_token_gets_hello_with_current_state(self):
        self.bridge.send({"type": "sink", "mode": "both"})  # no phone yet: remembered for the hello
        with self.client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "auth", "token": TOKEN})
            hello = ws.receive_json()
            self.assertEqual(hello, {"type": "hello", "state": "sleep", "mode": "standby", "sink": "both"})
            self.assertTrue(self.handler.wait_for("on_connected"))
            self.assertTrue(self.bridge.connected)
        self.assertTrue(wait_until(lambda: ("on_connected", False) in self.handler.calls))
        self.assertFalse(self.bridge.connected)

    def test_client_messages_are_validated_and_dispatched(self):
        ws = self._connect()
        ws.send_json({"type": "text", "text": "  what's the time  "})
        ws.send_json({"type": "text", "text": "   "})                     # empty: ignored
        ws.send_json({"type": "control", "action": "lock"})
        ws.send_json({"type": "control", "action": "shutdown"})            # not a phone control: ignored
        ws.send_json({"type": "sink", "mode": "phone"})
        ws.send_json({"type": "sink", "mode": "everywhere"})               # invalid: ignored
        ws.send_json({"type": "ptt", "down": True})
        ws.send_bytes(b"\x01\x00" * 480)
        ws.send_bytes(b"\x01\x00\x02")                                     # odd length: dropped
        ws.send_bytes(b"\x00" * 40000)                                     # oversized: dropped
        ws.send_json({"type": "ptt", "down": False})
        ws.send_json({"type": "handsfree", "on": True})
        self.assertTrue(self.handler.wait_for("on_handsfree"))
        calls = [c for c in self.handler.calls if c[0] != "on_connected"]
        self.assertEqual(calls, [("on_text", "what's the time"), ("on_control", "lock"), ("on_sink", "phone"),
                                 ("on_ptt", True), ("on_audio", b"\x01\x00" * 480), ("on_ptt", False),
                                 ("on_handsfree", True)])

    def test_pc_messages_and_audio_reach_the_phone(self):
        ws = self._connect()
        self.assertTrue(self.bridge.send({"type": "state", "state": "listening"}))
        self.assertEqual(ws.receive_json(), {"type": "state", "state": "listening"})
        pcm = struct.pack("<4h", 1, -1, 300, -300)
        self.bridge.forward_audio(("audio", 7, 24000, pcm))
        self.assertEqual(ws.receive_bytes(), struct.pack("<II", 7, 24000) + pcm)
        self.bridge.forward_audio(("flush", 7))
        self.assertEqual(ws.receive_json(), {"type": "flush", "turn": 7})
        self.assertEqual(self.bridge.state["state"], "listening")

    def test_newer_phone_session_replaces_the_old_one(self):
        from starlette.websockets import WebSocketDisconnect
        first = self._connect()
        self._connect()
        with self.assertRaises(WebSocketDisconnect) as caught:
            first.receive_text()
        self.assertEqual(caught.exception.code, 4000)
        self.assertTrue(self.bridge.connected)

    def test_static_files_have_security_headers_and_nothing_else_is_served(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        csp = page.headers["content-security-policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(page.headers["x-content-type-options"], "nosniff")
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        for name in ("app.js", "worklet.js", "sw.js", "style.css", "manifest.webmanifest", "icon.svg"):
            self.assertEqual(self.client.get("/" + name).status_code, 200, name)
        for path in ("/bridge.py", "/..%2Fepsilon.json", "/docs", "/openapi.json", "/secrets"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_page_scripts_use_only_ids_that_exist(self):
        import re
        html = (bridge_module.WEB / "index.html").read_text(encoding="utf-8")
        script = (bridge_module.WEB / "app.js").read_text(encoding="utf-8")
        ids = set(re.findall(r'id="([\w-]+)"', html))
        used = set(re.findall(r'\$\("([\w-]+)"\)', script))
        self.assertTrue(used)
        self.assertEqual(used - ids, set())
        self.assertNotIn("<script>", html)  # the CSP forbids inline script

    def test_pairing_endpoint_redeems_once(self):
        code = self.pairing.create()
        wrong = f"{(int(code) + 1) % 1_000_000:06d}"
        self.assertEqual(self.client.post("/pair", json={"code": wrong}).status_code, 403)
        good = self.client.post("/pair", json={"code": code})
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.json(), {"token": TOKEN})
        self.assertEqual(good.headers["cache-control"], "no-store")
        self.assertEqual(self.client.post("/pair", json={"code": code}).status_code, 403)  # single use
        self.assertEqual(self.client.post("/pair", content=b"garbage").status_code, 403)

    def test_pairing_endpoint_is_rate_limited(self):
        code = self.pairing.create()
        for _ in range(10):
            self.client.post("/pair", json={"code": "000000" if code != "000000" else "111111"})
        self.assertEqual(self.client.post("/pair", json={"code": code}).status_code, 429)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "secrets" / "pair.json"

    def test_codes_expire_and_lock_after_five_attempts(self):
        now = [1000.0]
        codes = PairingCodes(self.path, clock=lambda: now[0])
        code = codes.create(minutes=10)
        self.assertNotIn(code, self.path.read_text())  # stored hashed
        now[0] += 601
        self.assertFalse(codes.redeem(code))
        code = codes.create()
        for _ in range(5):
            self.assertFalse(codes.redeem("999999" if code != "999999" else "888888"))
        self.assertFalse(codes.redeem(code))  # locked out even with the right code
        code = codes.create()
        self.assertTrue(codes.redeem(code))
        self.assertFalse(self.path.exists())

    def test_token_is_generated_once_and_compared_safely(self):
        path = Path(self.folder.name) / "bridge.json"
        first = load_token(Settings(), path)
        self.assertGreaterEqual(len(first), 40)
        self.assertEqual(load_token(Settings(), path), first)
        self.assertEqual(load_token(Settings(bridge_token="mine" * 10), path), "mine" * 10)
        self.assertTrue(token_ok(first, first))
        for bad in (None, "", 123, first[:-1], first + "x"):
            self.assertFalse(token_ok(first, bad))

    def test_pairing_url_keeps_the_token_in_the_fragment(self):
        url = pairing_url("desk-pc.tail1234.ts.net.", TOKEN)
        self.assertEqual(url, f"https://desk-pc.tail1234.ts.net/#token={TOKEN}")


class SupervisorPhoneTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Supervisor(Settings())
        self.runtime.bridge = Mock()

    def _fake_wake(self):
        def wake():
            self.runtime.mode = "loading"
            self.runtime.commands = queue.Queue()
        self.runtime._wake = Mock(side_effect=wake)

    def test_typed_phone_request_wakes_from_standby(self):
        self._fake_wake()
        self.runtime._phone_command("phone_text", "what's on my calendar")
        self.runtime._wake.assert_called_once()
        kind, turn, payload = self.runtime.commands.get_nowait()
        self.assertEqual((kind, payload), ("text", {"text": "what's on my calendar", "origin": "phone"}))
        self.assertEqual(turn, self.runtime.epoch.value)

    def test_push_to_talk_sends_one_phone_utterance(self):
        runtime = self.runtime
        runtime.mode, runtime.commands = "awake", queue.Queue()
        runtime._phone_input(("ptt", True))
        self.assertTrue(runtime.playback_paused.is_set())  # barge-in pauses Epsilon everywhere
        frame = struct.pack("<480h", *([1200] * 480))
        for _ in range(20):
            runtime._phone_input(("audio", frame))
        runtime._phone_input(("ptt", False))
        kind, candidate, payload = runtime.commands.get_nowait()
        self.assertEqual(kind, "audio")
        self.assertEqual(candidate, runtime.capture_id.value)
        self.assertEqual(payload["origin"], "phone")
        self.assertEqual(payload["pcm"], frame * 20)
        self.assertIsNone(runtime._phone_ptt)

    def test_a_tap_resumes_the_reply_instead_of_sending_audio(self):
        runtime = self.runtime
        runtime.mode, runtime.commands = "awake", queue.Queue()
        runtime._phone_input(("ptt", True))
        runtime._phone_input(("audio", b"\x00\x01" * 480))
        runtime._phone_input(("ptt", False))
        self.assertTrue(runtime.commands.empty())
        self.assertFalse(runtime.playback_paused.is_set())

    def test_push_to_talk_is_capped_at_thirty_seconds(self):
        runtime = self.runtime
        runtime.mode, runtime.commands = "awake", queue.Queue()
        runtime._phone_input(("ptt", True))
        for _ in range(1300):
            runtime._phone_input(("audio", b"\x00\x01" * 480))
        self.assertEqual(len(runtime._phone_ptt), 1100)

    def test_hands_free_frames_are_ignored_in_standby_and_when_off(self):
        runtime = self.runtime
        runtime._phone_vad = Mock()
        runtime._phone_input(("audio", b"\x00\x01" * 480))
        runtime._phone_input(("handsfree", True))
        runtime._phone_input(("audio", b"\x00\x01" * 480))  # standby: hands-free never wakes by itself
        runtime._phone_vad.is_speech.assert_not_called()

    def test_disconnect_drops_a_half_finished_push_to_talk(self):
        runtime = self.runtime
        runtime._phone_ptt, runtime._phone_handsfree = [b"\x00\x00"], True
        runtime._phone_command("phone_connected", False)
        self.assertIsNone(runtime._phone_ptt)
        self.assertFalse(runtime._phone_handsfree)
        self.assertFalse(runtime.phone_connected)

    def test_sink_switch_from_phone_reaches_worker_and_phone(self):
        runtime = self.runtime
        runtime.mode, runtime.commands = "awake", queue.Queue()
        runtime._phone_command("phone_sink", "phone")
        self.assertEqual(runtime.sink_mode, "phone")
        self.assertEqual(runtime.commands.get_nowait(), ("sink", 0, "phone"))
        runtime.bridge.send.assert_called_with({"type": "sink", "mode": "phone"})

    def test_spoken_sink_switch_from_worker_updates_supervisor_and_phone(self):
        runtime = self.runtime
        runtime._event(("sink", 5, "both"))  # spans turns: never dropped as stale
        self.assertEqual(runtime.sink_mode, "both")
        runtime.bridge.send.assert_called_with({"type": "sink", "mode": "both"})

    def test_stop_button_cancels_the_reply(self):
        runtime = self.runtime
        runtime.mode = "awake"
        before = runtime.epoch.value
        runtime.playback_paused.set()
        runtime._phone_command("phone_control", "stop")
        self.assertEqual(runtime.epoch.value, before + 1)
        self.assertFalse(runtime.playback_paused.is_set())

    def test_worker_audio_is_forwarded_to_the_bridge(self):
        runtime = self.runtime
        runtime.phone_audio = queue.Queue()
        runtime.phone_audio.put(("audio", 3, 24000, b"\x00\x00"))
        runtime.phone_audio.put(("end", 3))
        thread = threading.Thread(target=runtime._forward_phone_audio, daemon=True)
        thread.start()
        self.assertTrue(wait_until(lambda: runtime.bridge.forward_audio.call_count == 2))
        runtime.closed.set()
        thread.join(1)
        runtime.bridge.forward_audio.assert_any_call(("end", 3))

    def test_phase8_mic_arbitration_and_phone_echo_flags(self):
        runtime = Supervisor(Settings(audio_mode="speakers"))
        runtime.bridge = Mock()
        runtime.mode, runtime.commands = "awake", queue.Queue()
        runtime._vad = Mock(**{"is_speech.return_value": True})
        runtime._phone_vad = Mock()
        voice, silence = b"\x00\x60" * 480, b"\x00\x00" * 480
        # While phone PTT is held, PC mic frames are ignored (one active mic at a time).
        runtime._phone_input(("ptt", True))
        runtime._audio(voice)
        runtime._vad.is_speech.assert_not_called()
        runtime._phone_input(("ptt", False))
        # Phone hands-free during PC speaker playback flags echo_risk without pausing PC playback immediately.
        runtime._phone_mic_until = 0.0
        runtime._pc_mic_until = 0.0
        runtime.speaking = True
        runtime.playback_paused.clear()
        runtime._phone_input(("handsfree", True))
        for _ in range(10):
            runtime._phone_vad.is_speech.return_value = True
            runtime._phone_input(("audio", voice))
        for _ in range(25):
            runtime._phone_vad.is_speech.return_value = False
            runtime._phone_input(("audio", silence))
        self.assertFalse(runtime.playback_paused.is_set(), "wait for self-echo check before cutting off PC speakers")
        kind, _, payload = runtime.commands.get_nowait()
        self.assertEqual(kind, "audio")
        self.assertEqual(payload["origin"], "phone")
        self.assertTrue(payload["during_playback"])
        self.assertTrue(payload["echo_risk"])
        # While PC mic is actively capturing, phone hands-free frames are suppressed.
        runtime._phone_mic_until = 0.0
        runtime.segmenter.active = True
        runtime._phone_vad.is_speech.reset_mock()
        runtime._phone_input(("audio", voice))
        runtime._phone_vad.is_speech.assert_not_called()


class SinkTests(unittest.TestCase):
    def _speech(self, mode, ready=True):
        from epsilon.speech import Speech
        speech = Speech.__new__(Speech)
        from collections import OrderedDict
        speech.sink_mode, speech.phone_ready, speech.phone_out, speech.origins = mode, ready, queue.Queue(), OrderedDict()
        return speech

    def test_follow_me_answers_where_the_request_came_from(self):
        speech = self._speech("follow_me")
        speech.set_origin(1, "phone")
        speech.set_origin(2, "pc")
        self.assertEqual(speech.sinks(1), {"phone"})
        self.assertEqual(speech.sinks(2), {"pc"})
        self.assertEqual(speech.sinks(99), {"pc"})  # announcements and unknown turns stay on the PC

    def test_fixed_sinks_and_fallback_when_the_phone_is_gone(self):
        self.assertEqual(self._speech("both").sinks(1), {"pc", "phone"})
        self.assertEqual(self._speech("phone").sinks(1), {"phone"})
        self.assertEqual(self._speech("pc").sinks(1), {"pc"})
        self.assertEqual(self._speech("phone", ready=False).sinks(1), {"pc"})  # never go silent
        speech = self._speech("follow_me", ready=False)
        speech.set_origin(1, "phone")
        self.assertEqual(speech.sinks(1), {"pc"})

    def test_origins_are_bounded(self):
        speech = self._speech("follow_me")
        for turn in range(100):
            speech.set_origin(turn, "phone")
        self.assertEqual(len(speech.origins), 64)

    def test_spoken_hop_phrases(self):
        from epsilon.brain import HOP_RE
        from epsilon.core import normalize
        cases = {"Switch to my phone.": "phone", "epsilon, hand it over to my phone": "phone",
                 "continue on my phone please": "phone", "Could you transfer it to my phone?": "phone",
                 "move audio over to my phone": "phone", "put it on my phone": "phone",
                 "Go back to the PC": "pc", "back to the computer": "pc",
                 "switch to the speakers": "pc", "send it back to the pc": "pc",
                 "answer on both devices": "both", "follow me": "follow_me",
                 "open the phone link app": None, "call my phone": None}
        for said, expected in cases.items():
            found = HOP_RE.fullmatch(" ".join(normalize(said).split()))
            got = next((n for n in ("phone", "pc", "both", "follow_me") if found and found.group(n)), None)
            self.assertEqual(got, expected, said)


# ---------------------------------------------------------------------------- smart home
def entity(entity_id, state="off", **attributes):
    return {"entity_id": entity_id, "state": state, "attributes": attributes}


HOUSE = [
    entity("light.kitchen_ceiling", friendly_name="Kitchen Ceiling"),
    entity("light.kitchen_counter", friendly_name="Kitchen Counter"),
    entity("light.desk_lamp", "on", friendly_name="Desk Lamp", brightness=128),
    entity("light.bedroom_lamp", friendly_name="Bedroom Lamp"),
    entity("switch.kitchen_coffee_maker", friendly_name="Kitchen Coffee Maker"),
    entity("lock.front_door", "locked", friendly_name="Front Door"),
    entity("cover.garage", "closed", friendly_name="Garage Door", device_class="garage"),
    entity("cover.office_blinds", "open", friendly_name="Office Blinds", current_position=100),
    entity("climate.hallway", "heat", friendly_name="Thermostat", temperature=21, current_temperature=19.5,
           min_temp=7, max_temp=30),
    entity("scene.movie_night", "scening", friendly_name="Movie Night"),
    entity("sensor.living_room_temperature", "22.4", friendly_name="Living Room Temperature",
           unit_of_measurement="°C"),
]


class FakeHA:
    def __init__(self, states=None, apply=True):
        self.data = {s["entity_id"]: json.loads(json.dumps(s)) for s in (states or HOUSE)}
        self.calls, self.apply = [], apply

    def states(self, fresh=False):
        return list(self.data.values())

    def state(self, entity_id):
        return self.data.get(entity_id, {})

    def service(self, kind, service, data):
        self.calls.append((kind, service, data))
        if self.apply and service in ("turn_on", "turn_off"):
            self.data[data["entity_id"]]["state"] = service[5:]
        return []


def ids(found):
    return [e["entity_id"] for e in found]


class SmartHomeMatchTests(unittest.TestCase):
    def test_rooms_plurals_and_kinds(self):
        self.assertEqual(ids(match("the kitchen lights", HOUSE)), ["light.kitchen_ceiling", "light.kitchen_counter"])
        self.assertEqual(ids(match("desk lamp", HOUSE)), ["light.desk_lamp"])
        self.assertEqual(ids(match("the lamp", HOUSE)), ["light.desk_lamp", "light.bedroom_lamp"])
        self.assertEqual(len(match("all the lights", HOUSE)), 4)
        self.assertEqual(ids(match("coffee maker", HOUSE)), ["switch.kitchen_coffee_maker"])
        self.assertEqual(ids(match("bed room lamp", HOUSE)), ["light.bedroom_lamp"])  # misheard split word
        self.assertEqual(ids(match("thermostat", HOUSE)), ["climate.hallway"])
        self.assertEqual(match("the jacuzzi", HOUSE), [])
        self.assertEqual(match("", HOUSE), [])

    def test_kind_words_are_optional_on_either_side(self):
        house = [entity("light.kitchen", friendly_name="Kitchen Light"), entity("light.hall", friendly_name="Hall")]
        self.assertEqual(ids(match("kitchen lamp", house)), ["light.kitchen"])
        self.assertEqual(ids(match("the hall light", house)), ["light.hall"])

    def test_actions_are_normalized(self):
        self.assertEqual(normalize_action("Turn Off"), ("off", ""))
        self.assertEqual(normalize_action("dim"), ("set", "30"))
        self.assertEqual(normalize_action("dim", "10%"), ("set", "10%"))
        self.assertEqual(normalize_action("make it", "blue"), ("set", "blue"))
        with self.assertRaises(HomeError):
            normalize_action("explode")

    def test_service_plans(self):
        lamp, blinds = entity("light.desk_lamp"), entity("cover.office_blinds")
        self.assertEqual(plan(lamp, "set", "40 percent"),
                         ("light", "turn_on", {"entity_id": "light.desk_lamp", "brightness_pct": 40}))
        self.assertEqual(plan(lamp, "set", "Blue")[2]["color_name"], "blue")
        self.assertEqual(plan(lamp, "on", "warm")[2]["color_temp_kelvin"], 2700)
        self.assertEqual(plan(lamp, "off"), ("light", "turn_off", {"entity_id": "light.desk_lamp"}))
        self.assertEqual(plan(blinds, "close")[1], "close_cover")
        self.assertEqual(plan(blinds, "set", "25")[2]["position"], 25)
        thermostat = HOUSE[8]
        self.assertEqual(plan(thermostat, "set", "22.5")[2]["temperature"], 22.5)
        for bad in ((thermostat, "set", "80"), (lamp, "set", "sparkly"), (lamp, "open", ""),
                    (HOUSE[9], "off", ""), (blinds, "set", "150")):
            with self.assertRaises(HomeError):
                plan(*bad)

    def test_locks_alarms_and_garage_doors_are_refused(self):
        for item in (HOUSE[5], HOUSE[6], entity("alarm_control_panel.home")):
            with self.assertRaises(HomeError) as caught:
                plan(item, "on")
            self.assertEqual(str(caught.exception), smart_home.REFUSAL)


class SmartHomeControlTests(unittest.TestCase):
    def home(self, client=None, **config):
        return SmartHome(config=config, client=client, sleep=lambda s: None)

    def test_not_configured_is_a_helpful_message(self):
        ok, text, *_ = SmartHome(config={}).control("desk lamp", "on")
        self.assertFalse(ok)
        self.assertEqual(text, smart_home.NOT_CONFIGURED)

    def test_controls_and_verifies_a_room(self):
        client = FakeHA()
        ok, text, verified, data = self.home(client).control("kitchen lights", "turn on")
        self.assertTrue(ok and verified)
        self.assertEqual(text, "Kitchen Ceiling and Kitchen Counter are on.")
        self.assertEqual([c[1] for c in client.calls], ["turn_on", "turn_on"])
        self.assertEqual(data["entities"], ["light.kitchen_ceiling", "light.kitchen_counter"])

    def test_brightness_and_temperature_wording(self):
        client = FakeHA()
        self.assertEqual(self.home(client).control("desk lamp", "dim", "20")[1], "Desk Lamp is set to 20 percent.")
        self.assertEqual(self.home(client).control("thermostat", "set", "22")[1], "Thermostat is set to 22 degrees.")

    def test_unconfirmed_change_is_reported_honestly(self):
        ok, text, verified, _ = self.home(FakeHA(apply=False)).control("bedroom lamp", "on")
        self.assertTrue(ok)
        self.assertFalse(verified)
        self.assertIn("couldn't confirm", text)

    def test_refused_and_unknown_devices(self):
        client = FakeHA()
        ok, text, *_ = self.home(client).control("front door", "open")
        self.assertFalse(ok)
        self.assertEqual(text, smart_home.REFUSAL)
        ok, text, *_ = self.home(client).control("garage door", "open")
        self.assertFalse(ok)
        self.assertEqual(client.calls, [])
        ok, text, *_ = self.home(client).control("jacuzzi", "on")
        self.assertFalse(ok)
        self.assertIn("couldn't find", text)

    def test_status(self):
        home = self.home(FakeHA())
        self.assertEqual(home.status("desk lamp")[1], "Desk Lamp is on at 50 percent.")
        self.assertEqual(home.status("living room temperature")[1], "Living Room Temperature is 22.4 °C.")
        self.assertEqual(home.status("thermostat")[1],
                         "Thermostat is heat, set to 21 degrees, and it's 19.5 degrees now.")
        summary = home.status("")[1]
        self.assertTrue(summary.startswith("Desk Lamp is on"), summary)

    def test_scenes_from_home_assistant_and_macros(self):
        client = FakeHA()
        ok, text, *_ = self.home(client).scene("movie night")
        self.assertTrue(ok)
        self.assertEqual(client.calls, [("scene", "turn_on", {"entity_id": "scene.movie_night"})])
        client = FakeHA()
        opener = MagicMock()
        opener.return_value.__enter__.return_value.status = 200
        home = SmartHome(config={"scenes": {"work mode": [
                             {"entity": "light.desk_lamp", "action": "set", "value": "80"},
                             "scene.movie_night", {"lan": "fan", "action": "on"}]},
                             "lan": {"fan": {"on": "http://192.168.1.50/on"}}},
                         client=client, lan_opener=opener, sleep=lambda s: None)
        ok, text, *_ = home.scene("work mode")
        self.assertTrue(ok, text)
        self.assertEqual(text, "Work mode is set, sir.")
        self.assertEqual([c[1] for c in client.calls], ["turn_on", "turn_on"])
        self.assertEqual(opener.call_args[0][0].full_url, "http://192.168.1.50/on")


class LanAndClientTests(unittest.TestCase):
    def test_private_url_guard(self):
        for url in ("http://192.168.1.40/cm?cmnd=Power%20On", "http://10.0.0.5:8080/relay/0?turn=on",
                    "https://172.16.4.2/"):
            self.assertTrue(private_url(url), url)
        for url in ("http://8.8.8.8/", "http://127.0.0.1:47864/", "http://169.254.169.254/latest",
                    "ftp://192.168.1.2/", "http://192.168.1.2:99999/", "javascript:alert(1)", "",
                    "http://[::1]/", "http://0.0.0.0/"):
            self.assertFalse(private_url(url), url)
        local = lambda host, port: [(2, 1, 6, "", ("192.168.1.77", port))]
        public = lambda host, port: [(2, 1, 6, "", ("93.184.216.34", port))]
        self.assertTrue(private_url("http://desk-lamp.local/on", local))
        self.assertFalse(private_url("http://desk-lamp.example/on", public))

    def test_lan_presets_call_only_private_devices(self):
        opener = MagicMock()
        opener.return_value.__enter__.return_value.status = 200
        home = SmartHome(config={"lan": {"desk lamp": {"on": "http://192.168.1.40/on", "off": "http://1.2.3.4/off"}}},
                         lan_opener=opener)
        self.assertEqual(home.control("the desk lamp", "on")[:3], (True, "The desk lamp is on.", True))
        ok, text, *_ = home.control("desk lamp", "off")
        self.assertFalse(ok)
        self.assertIn("local network", text)
        self.assertEqual(opener.call_count, 1)
        ok, text, *_ = home.control("desk lamp", "toggle")
        self.assertFalse(ok)
        self.assertIn("no toggle preset", text)

    def test_home_assistant_client_requests_and_errors(self):
        seen = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, limit):
                return b'[{"entity_id": "light.x", "state": "on"}]'

        def opener(request, timeout):
            seen.append((request.full_url, request.get_method(), request.get_header("Authorization"), timeout))
            return Response()
        client = smart_home.HomeAssistant("http://ha.local:8123/", "abc", opener=opener)
        self.assertEqual(client.states()[0]["entity_id"], "light.x")
        client.service("light", "turn_on", {"entity_id": "light.x"})
        self.assertEqual(seen[0], ("http://ha.local:8123/api/states", "GET", "Bearer abc", smart_home.TIMEOUT))
        self.assertEqual(seen[1][:2], ("http://ha.local:8123/api/services/light/turn_on", "POST"))

        def denied(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

        def offline(request, timeout):
            raise urllib.error.URLError("timed out")
        with self.assertRaisesRegex(HomeError, "access token"):
            smart_home.HomeAssistant("http://ha.local:8123", "bad", opener=denied).states()
        with self.assertRaisesRegex(HomeError, "can't reach"):
            smart_home.HomeAssistant("http://ha.local:8123", "abc", opener=offline).states()
        with self.assertRaises(HomeError):
            smart_home.HomeAssistant("file:///etc/passwd", "abc")

    def test_bad_config_file_is_a_spoken_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ha.json"
            self.assertEqual(smart_home.load_config(path), {})
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(HomeError):
                smart_home.load_config(path)

    def test_home_domain_is_offered_to_the_planner(self):
        from epsilon.agent import DOMAINS, INTENT_SCHEMA
        from epsilon.actions import WindowsEnvironment
        self.assertEqual(DOMAINS["home"], ["home_control", "home_status", "home_scene"])
        tools = INTENT_SCHEMA["anyOf"][0]["properties"]["steps"]["items"]["properties"]["tool"]["enum"]
        self.assertIn("home_scene", tools)
        for name in DOMAINS["home"]:
            self.assertTrue(callable(getattr(WindowsEnvironment, name)))


if __name__ == "__main__":
    unittest.main()
