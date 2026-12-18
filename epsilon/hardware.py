"""Phase 16: Physical Hardware Bridge over USB Serial (ESP32 Desk Controller).

Talks JSON-lines over a USB COM port at 115200 baud so it bypasses ISP Wi-Fi client isolation completely.
Zero cloud, zero Wi-Fi provisioning, and zero heavy dependencies (pyserial is imported lazily).

Protocol (PC -> ESP32):
    {"cmd": "ping"}
    {"cmd": "led", "state": "listening|thinking|speaking|standby|alert", "volume": 0.0..1.0}
    {"cmd": "ir_send", "protocol": "NEC", "code": "0x20DF10EF", "bits": 32, "raw": [...]}
    {"cmd": "ir_learn", "timeout_ms": 8000}
    {"cmd": "servo", "pan": 90, "tilt": 90}
    {"cmd": "oled", "state": "listening", "line1": "...", "line2": "..."}
    {"cmd": "relay", "channel": 1, "on": true}

Protocol (ESP32 -> PC):
    {"event": "pong", "fw": "epsilon-esp32-1.0"}
    {"event": "presence", "present": true}
    {"event": "env", "temp_c": 27.4, "humidity": 61.2}
    {"event": "ir_learned", "protocol": "NEC", "code": "0x20DF10EF", "bits": 32}
    {"event": "ack", "cmd": "relay", "ok": true}
"""
import json
import logging
from pathlib import Path
import re
import threading
import time
from .core import ROOT
from .storage import read_json, write_json

log = logging.getLogger("epsilon")

IR_CODES_FILE = ROOT / "secrets" / "ir_codes.json"
DEFAULT_BAUD = 115200
SAFETY_BLOCKED_RELAYS = frozenset({
    "lock", "locks", "door", "doors", "deadbolt", "garage", "gate",
    "alarm", "security", "heater", "stove", "oven", "gas", "burner", "iron",
})
ESP32_PORT_HINTS = ("cp210", "ch340", "ch910", "ftdi", "esp32", "usb serial", "usb-serial", "silicon labs")
VALID_LED_STATES = frozenset({"standby", "listening", "thinking", "speaking", "alert", "muted", "sentry", "off"})


def _norm_key(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def is_relay_blocked(name):
    """Refuses high-risk or life-safety appliance names on USB relays."""
    words = set(re.findall(r"[a-z]+", str(name or "").lower()))
    return bool(words & SAFETY_BLOCKED_RELAYS)


def detect_esp32_port():
    """Finds a likely ESP32 USB-UART COM port via pyserial, or returns '' if none/pyserial missing."""
    try:
        from serial.tools import list_ports
    except Exception:
        return ""
    try:
        ports = list(list_ports.comports())
    except Exception:
        return ""
    for port in ports:
        desc = f"{getattr(port, 'description', '')} {getattr(port, 'manufacturer', '')}".lower()
        if any(hint in desc for hint in ESP32_PORT_HINTS):
            return str(port.device)
    return ""


class IRCodesStore:
    """Stores learned IR remote codes in git-ignored secrets/ir_codes.json."""

    def __init__(self, path=IR_CODES_FILE):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self):
        with self._lock:
            data = read_json(self.path, {})
            return data if isinstance(data, dict) else {}

    def get(self, device, command):
        data = self.load()
        dev = data.get(_norm_key(device))
        if not isinstance(dev, dict):
            return None
        return dev.get(_norm_key(command))

    def save(self, device, command, payload):
        dkey, ckey = _norm_key(device), _norm_key(command)
        if not dkey or not ckey or not isinstance(payload, dict):
            return False
        with self._lock:
            data = read_json(self.path, {})
            if not isinstance(data, dict):
                data = {}
            dev = data.setdefault(dkey, {})
            if not isinstance(dev, dict):
                dev = data[dkey] = {}
            dev[ckey] = dict(payload)
            write_json(self.path, data)
        return True

    def list_devices(self):
        data = self.load()
        return {dev: sorted(cmds.keys()) for dev, cmds in data.items() if isinstance(cmds, dict)}


class HardwareBridge:
    """Thread-safe JSON-lines USB serial bridge to an ESP32 desk controller.

    Safe to construct when pyserial is not installed or no ESP32 is plugged in:
    every command returns `(False, clear_reason)` instead of raising.
    """

    def __init__(self, port="auto", baud=DEFAULT_BAUD, *, ir_store=None, on_presence=None,
                 on_env=None, serial_factory=None):
        self.configured_port = str(port or "auto").strip()
        self.baud = int(baud or DEFAULT_BAUD)
        self.ir_store = ir_store or IRCodesStore()
        self.on_presence = on_presence
        self.on_env = on_env
        self._serial_factory = serial_factory

        self._lock = threading.Lock()
        self._ser = None
        self._port = ""
        self._thread = None
        self._stop = threading.Event()
        self._learn_event = threading.Event()
        self._learned_code = None
        self._last_led_at = 0.0
        self._last_led_state = ""

        # Latest telemetry received from ESP32
        self.present = None
        self.presence_at = 0.0
        self.env = {}          # {"temp_c": float, "humidity": float, "at": float}
        self.firmware = ""
        self.pan = 90
        self.tilt = 90

    @property
    def connected(self):
        with self._lock:
            return self._ser is not None and bool(getattr(self._ser, "is_open", True))

    @property
    def port(self):
        return self._port

    def connect(self):
        """Opens the configured or auto-detected ESP32 serial port and starts the reader loop."""
        with self._lock:
            if self._ser is not None and getattr(self._ser, "is_open", True):
                return True, f"Hardware bridge already connected on {self._port}."
            target = detect_esp32_port() if self.configured_port.lower() in ("", "auto") else self.configured_port
            if not target:
                return False, "No ESP32 USB serial port detected."
            try:
                if self._serial_factory is not None:
                    ser = self._serial_factory(target, self.baud)
                else:
                    import serial
                    ser = serial.Serial(target, self.baud, timeout=0.5, write_timeout=1.0)
            except ImportError:
                return False, "pyserial isn't installed yet (install it with uv pip install pyserial)."
            except Exception as exc:
                return False, f"Could not open {target}: {exc}"
            self._ser = ser
            self._port = target
            self._stop.clear()
            self._thread = threading.Thread(target=self._reader_loop, daemon=True, name="epsilon-esp32")
            self._thread.start()
        self.send_raw({"cmd": "ping"})
        log.info("Hardware bridge connected on %s @ %d", target, self.baud)
        return True, f"Connected to ESP32 hardware bridge on {target}."

    def close(self):
        self._stop.set()
        with self._lock:
            ser, self._ser = self._ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        self._thread = None

    def send_raw(self, payload):
        """Serializes a dict as one JSON line and writes it to the ESP32."""
        line = (json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        with self._lock:
            if self._ser is None or not getattr(self._ser, "is_open", True):
                return False, "ESP32 hardware bridge isn't connected."
            try:
                self._ser.write(line)
                if hasattr(self._ser, "flush"):
                    self._ser.flush()
                return True, "sent"
            except Exception as exc:
                log.warning("ESP32 write failed: %s", exc)
                return False, f"Hardware write failed: {exc}"

    # ------------------------------------------------------------------ outgoing commands
    def led_state(self, state, volume=0.0):
        """Syncs desk WS2812B LED strip with Epsilon's state and speaking amplitude."""
        st = str(state or "standby").lower()
        if st not in VALID_LED_STATES:
            st = "standby"
        vol = round(max(0.0, min(1.0, float(volume or 0.0))), 3)
        now = time.monotonic()
        # Throttle continuous speaking volume frames to ~20 Hz while passing state transitions immediately.
        if st == self._last_led_state and now - self._last_led_at < 0.05:
            return True, "throttled"
        self._last_led_state = st
        self._last_led_at = now
        return self.send_raw({"cmd": "led", "state": st, "volume": vol})

    def oled_update(self, state, line1="", line2=""):
        """Updates an optional desk OLED/TFT display."""
        return self.send_raw({
            "cmd": "oled",
            "state": str(state or "")[:20],
            "line1": str(line1 or "")[:40],
            "line2": str(line2 or "")[:40],
        })

    def servo_move(self, pan=None, tilt=None):
        """Moves the pan-tilt desk camera mount, clamped safely to [0, 180] degrees."""
        if pan is not None:
            self.pan = max(0, min(180, int(round(float(pan)))))
        if tilt is not None:
            self.tilt = max(0, min(180, int(round(float(tilt)))))
        ok, msg = self.send_raw({"cmd": "servo", "pan": self.pan, "tilt": self.tilt})
        if not ok:
            return False, msg
        return True, f"Moved camera mount to pan {self.pan}°, tilt {self.tilt}°."

    def relay_set(self, channel, on=True, *, name=""):
        """Toggles a low-voltage USB relay channel after safety-name checks."""
        if name and is_relay_blocked(name):
            return False, f"I won't switch '{name}' over a desk relay for safety reasons."
        try:
            ch = int(channel)
        except (TypeError, ValueError):
            return False, "Relay channel must be a number from 1 to 8."
        if not 1 <= ch <= 8:
            return False, "Relay channel must be between 1 and 8."
        flag = bool(on)
        ok, msg = self.send_raw({"cmd": "relay", "channel": ch, "on": flag})
        if not ok:
            return False, msg
        label = name or f"relay {ch}"
        return True, f"Turned {label} {'on' if flag else 'off'}."

    def ir_send(self, device, command):
        """Sends a previously learned IR code for `device` + `command` (e.g. 'aircon', 'power')."""
        code = self.ir_store.get(device, command)
        if not code:
            return False, f"I haven't learned the '{command}' IR command for {device} yet."
        payload = {"cmd": "ir_send", **code}
        ok, msg = self.send_raw(payload)
        if not ok:
            return False, msg
        return True, f"Sent {command} to {device}."

    def ir_learn(self, device, command, timeout=8.0):
        """Puts the ESP32 IR receiver into learn mode and stores the captured code."""
        if not self.connected:
            return False, "ESP32 hardware bridge isn't connected."
        self._learned_code = None
        self._learn_event.clear()
        ok, msg = self.send_raw({"cmd": "ir_learn", "timeout_ms": int(max(1.0, float(timeout)) * 1000)})
        if not ok:
            return False, msg
        if not self._learn_event.wait(timeout=max(1.0, float(timeout)) + 0.5):
            return False, f"Timed out waiting for an IR signal for {device} {command}."
        captured = self._learned_code
        if not captured:
            return False, "No IR signal was captured."
        self.ir_store.save(device, command, captured)
        return True, f"Learned '{command}' for {device}."

    def env_summary(self):
        """Spoken summary of latest desk temperature/humidity telemetry."""
        if not self.env:
            return "No room temperature sensor reading has arrived from the ESP32 yet."
        parts = []
        if self.env.get("temp_c") is not None:
            parts.append(f"{self.env['temp_c']:.1f}°C")
        if self.env.get("humidity") is not None:
            parts.append(f"{round(self.env['humidity'])}% humidity")
        return "The desk sensor reads " + " and ".join(parts) + "." if parts else "No sensor data yet."

    def status(self):
        return {
            "connected": self.connected,
            "port": self._port,
            "firmware": self.firmware,
            "present": self.present,
            "env": dict(self.env),
            "pan": self.pan,
            "tilt": self.tilt,
            "ir_devices": self.ir_store.list_devices(),
        }

    # ------------------------------------------------------------------ incoming event parser
    def handle_line(self, raw_line):
        """Parses one incoming JSON line from the ESP32 and dispatches callbacks."""
        text = raw_line.decode("utf-8", errors="ignore") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
        text = text.strip()
        if not text or not text.startswith("{"):
            return None
        try:
            event = json.loads(text)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        kind = str(event.get("event") or "").lower()
        now = time.time()
        if kind == "pong":
            self.firmware = str(event.get("fw") or "esp32")
        elif kind == "presence":
            self.present = bool(event.get("present"))
            self.presence_at = now
            if callable(self.on_presence):
                try:
                    self.on_presence(self.present)
                except Exception as exc:
                    log.debug("on_presence error: %s", exc)
        elif kind == "env":
            reading = {"at": now}
            if event.get("temp_c") is not None:
                reading["temp_c"] = round(float(event["temp_c"]), 2)
            if event.get("humidity") is not None:
                reading["humidity"] = round(float(event["humidity"]), 1)
            self.env = reading
            if callable(self.on_env):
                try:
                    self.on_env(dict(reading))
                except Exception as exc:
                    log.debug("on_env error: %s", exc)
        elif kind == "ir_learned":
            code = {k: event[k] for k in ("protocol", "code", "bits", "raw") if k in event}
            if code:
                self._learned_code = code
                self._learn_event.set()
        return event

    def _reader_loop(self):
        while not self._stop.is_set():
            with self._lock:
                ser = self._ser
            if ser is None:
                break
            try:
                line = ser.readline()
            except Exception as exc:
                if not self._stop.is_set():
                    log.warning("ESP32 serial disconnected: %s", exc)
                with self._lock:
                    self._ser = None
                break
            if line:
                self.handle_line(line)
