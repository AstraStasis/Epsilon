"""Lightweight wake supervisor. No Torch, Whisper, Kokoro or Ollama client imports."""
from collections import deque
import ctypes
import json
import multiprocessing as mp
import queue
import re
import threading
import time
import urllib.request
from pathlib import Path
import logging
from .core import ROOT, Segmenter, advance, current, normalize, put_latest, begin_capture

log = logging.getLogger("epsilon")

# Global hotkeys: Ctrl+Alt+<key>, no auto-repeat (MOD_ALT | MOD_CONTROL | MOD_NOREPEAT).
HOTKEY_MODS = 0x4003
ERROR_HOTKEY_ALREADY_REGISTERED = 1409
_user32 = None


def hotkey_vk(name):
    """'Space', a letter or digit, or F1-F24 -> Windows virtual-key code; None when it isn't one of those."""
    key = str(name or "").strip().upper()
    if key == "SPACE":
        return 0x20
    if re.fullmatch("[A-Z0-9]", key):
        return ord(key)
    match = re.fullmatch(r"F([1-9]|1\d|2[0-4])", key)
    return 0x6F + int(match[1]) if match else None


def hotkey_label(vk):
    names = {0x20: "Space", 0x1B: "Escape"}
    if vk in names:
        return names[vk]
    return f"F{vk - 0x6F}" if 0x70 <= vk <= 0x87 else chr(vk)


def register_hotkey(identifier, vk):
    """RegisterHotKey(Ctrl+Alt+vk) on the calling thread -> (registered, Win32 error code).

    The error is read with use_last_error: kernel32.GetLastError() through ctypes.windll can be overwritten by
    ctypes itself before it is read."""
    global _user32
    if _user32 is None:
        _user32 = ctypes.WinDLL("user32", use_last_error=True)
    if _user32.RegisterHotKey(None, identifier, HOTKEY_MODS, vk):
        return True, 0
    return False, ctypes.get_last_error()


def hotkey_available(name):
    """--diagnose / --setup: can Ctrl+Alt+<name> be registered right now? (True, False or None = invalid key).
    A running Epsilon holds its own hotkey, so this reports False for it while Epsilon runs."""
    vk = hotkey_vk(name)
    if vk is None:
        return None
    result = {}

    def probe():  # a hotkey belongs to the thread that registered it: probe and release on a scratch thread
        ok, _ = register_hotkey(0xBFF0, vk)
        if ok:
            _user32.UnregisterHotKey(None, 0xBFF0)
        result["ok"] = ok

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(5)
    return result.get("ok")


class _ThreadJob:
    """An instant standby command on a supervisor thread, shaped like the multiprocessing.Process it replaces so
    _poll_standby/_command_done treat both the same way."""

    def __init__(self, target, args):
        self.thread = threading.Thread(target=target, args=args, daemon=True, name="epsilon-standby-instant")

    def start(self):
        self.thread.start()

    def is_alive(self):
        return self.thread.is_alive()

    def join(self, timeout=None):
        self.thread.join(timeout)

    def terminate(self):
        pass  # media keys, volume and lock finish within moments; there is nothing to kill

    def close(self):
        pass


def fullscreen_busy():
    """A fullscreen app or Direct3D game has the screen (SHQueryUserNotificationState 2 or 3): it wants the GPU."""
    try:
        state = ctypes.c_int(0)
        return ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0 and state.value in (2, 3)
    except Exception:
        return False


def _drain(events):
    """Everything waiting in a worker's event queue, without blocking."""
    drained = []
    while events is not None and len(drained) < 500:
        try:
            drained.append(events.get_nowait())
        except (queue.Empty, OSError, ValueError, EOFError):
            break
    return drained


def _stop_process(process, commands):
    """Ask the worker to shut down cleanly, then terminate and finally kill it."""
    try:
        if process.is_alive():
            put_latest(commands, ("shutdown", 0, None))
            process.join(timeout=2)
        if process.is_alive():
            process.terminate()
            process.join(timeout=3)
        if process.is_alive():
            process.kill()
            process.join(timeout=2)
        process.close()
    except Exception:
        log.exception("Stopping the awake worker failed")


_soundcard_lock = threading.Lock()
_soundcard_module = None


def _load_soundcard():
    """Import ``soundcard`` once, on a fresh thread that has no COM apartment yet.

    soundcard calls ``CoInitializeEx`` at import time and treats ``S_FALSE`` ("COM is already
    initialised on this thread") as an error. Importing it from a capture thread that had already
    called ``pythoncom.CoInitializeEx`` raised ``RuntimeError('Error 0x100000001')`` on every
    speakers-mode wake (Dec 8 log), so software AEC never ran.
    """
    global _soundcard_module
    with _soundcard_lock:
        if _soundcard_module is None:
            box = {}

            def target():
                try:
                    import soundcard
                    box["module"] = soundcard
                except BaseException as error:  # handed back to the caller's thread
                    box["error"] = error

            thread = threading.Thread(target=target, daemon=True, name="epsilon-soundcard-import")
            thread.start()
            thread.join(20)
            if "error" in box:
                raise box["error"]
            if "module" not in box:
                raise RuntimeError("soundcard import timed out")
            _soundcard_module = box["module"]
        return _soundcard_module


class Supervisor:
    def __init__(self, config, ui=None):
        self.config, self.ui = config, ui
        self.ctx = mp.get_context("spawn")
        self.epoch = self.ctx.Value("i", 0)
        self.capture_id = self.ctx.Value("i", 0)
        self.playback_paused = self.ctx.Event()
        self.process = self.commands = self.events = None
        self.current_volume = 0.0
        self.mode = "standby"
        self.busy = self.speaking = False
        self.last_activity = time.monotonic()
        self.load_started = 0.0
        self.audio_ended = {}
        self.reply_started = {}
        self.closed = threading.Event()
        self.control = queue.Queue()
        self.frames = queue.Queue(maxsize=40)
        self.segmenter = Segmenter(config)
        self.history = deque(maxlen=200)
        self.threads = []
        self._wake_recognizer = None
        self._ambient_rec = self._aside = None
        self._aside_talking = self.ctx.Event()
        self._ambient_context = deque(maxlen=4)
        self._next_aside = self._aside_started = 0
        self._stream = None
        self.hotkey_thread_id = None
        self.wake_hotkey = ""            # the wake/standby combination that actually registered (for logs/diagnose)
        self.wake_after = 0
        self.utterance_turn = 0
        self.wake_audio = deque(maxlen=300)
        self._vad = None
        self._duplex_control = None
        self.hidden = False
        self._clap = None
        if config.clap_wake:
            from .clap import ClapDetector
            self._clap = ClapDetector(min_peak=config.clap_min_peak)
        # Call mode: what the PC plays (e.g. friends on Discord) is transcribed as a second source.
        self.call_enabled = False
        self.call_frames = queue.Queue(maxsize=60)
        self._call_thread = None
        self._call_vad = None
        self._call_segmenter = Segmenter(config)
        self.speaking_until = 0.0
        self.ui_state, self._state_since = "sleep", time.monotonic()
        self._ducker = None
        from .audio_dsp import NoiseFloor
        self._noise = NoiseFloor()
        self._aec = self._aec_ref = None
        self._aec_on = False
        self._capture_flags = {}
        # Proactive: watchers tick here (they work from standby), presence notices the user coming back.
        self._watchers = None
        self._presence = None
        self._next_presence = 0.0
        self._pending = []        # (kind, payload, created) delivered to the next worker once it exists
        self.hold = False         # the worker has background work or queued announcements: no idle standby
        # Phone bridge: requests from the phone, replies routed to it (speech.py sinks).
        self.bridge = None
        self.phone_audio = None                      # worker -> phone audio (multiprocessing queue, per wake)
        self.phone_frames = queue.Queue(maxsize=600)  # ("audio", pcm) | ("ptt", bool) | ("handsfree", bool), in order
        self.phone_connected = False
        self.sink_mode = config.audio_sink
        self._phone_ptt = None                       # frames of a push-to-talk utterance in progress
        self._phone_candidate = None
        self._phone_handsfree = False
        self._phone_vad = None
        self._phone_segmenter = Segmenter(config)
        self._phone_capture_flags = {}
        self._phone_mic_until = 0.0
        self._pc_mic_until = 0.0
        self._effective_mode = "headphones" if config.audio_mode == "auto" else config.audio_mode
        self._next_mode_check = 0.0
        self._volume_sent = 0.0
        # Phase 10: "Epsilon, play some music" and passive offers, handled without waking the GPU worker.
        self._command_rec = self._tl_rec = self._ambient_tl = None
        self._command = None             # the standby command being handled: {"proc", "frames", "tail", ...}
        self._wake_tail = None           # bare "Epsilon" heard: listening briefly for the command that follows
        self._phone_confirm = None       # a destructive phone standby command waiting for "confirm" from the phone
        self._phone_waiting = deque()    # phone requests that arrived while a standby command was running
        self._phone_wake_rec = None      # wake-word grammar for phone hands-free audio in standby
        self._command_out = None         # results from the disposable standby_commands process
        self._listen_for = None          # armed reply listener after a spoken question ("Say confirm to continue.")
        self._phrase_until = 0.0         # Epsilon's standby voice is playing: the mic would hear it, so wait
        self._suggested = deque(maxlen=12)  # (time, sentence) of standby suggestions, for the topic cooldown
        self._said = None                # the suggestion process reports what it said here
        self._offered = {}               # offer topic -> time it was offered
        self._quiet_checked, self._quiet_why = -1e9, ""
        self._next_reminder_check = 0.0
        # Phase 12 warm standby: {"process", "commands", "events", "phone_audio", "since", "until", "checked"} of a
        # worker kept loaded (and silent) after sleep; the rest of the supervisor sees ordinary standby meanwhile.
        self._parked = None
        # Phase 12 tray icon: muting drops PC microphone frames (no wake word, clap or speech); the phone still works.
        self._tray = None
        self.mic_muted = False
        self.restart_requested = False
        # Phases 13-17: minimalist floating HUD cards, screen annotations, USB ESP32 bridge, desk sentry, phone camera
        self._hud = None
        self._annotator = None
        self._hardware = None
        self._sentry = None
        self._next_sentry = 0.0
        self._phone_camera = None

    def _detect_audio_mode(self):
        if self.config.audio_mode in ("headphones", "speakers"):
            return self.config.audio_mode
        try:
            import sounddevice as sd
            from .core import classify_output_device
            dev = self.config.output_device
            info = sd.query_devices(dev, "output") if dev is not None else sd.query_devices(kind="output")
            return classify_output_device(info.get("name", "") if isinstance(info, dict) else "")
        except Exception:
            return self._effective_mode or "headphones"

    def _refresh_audio_mode(self, now=None, force=False):
        if self.config.audio_mode != "auto":
            self._effective_mode = self.config.audio_mode
            return self._effective_mode
        now = time.monotonic() if now is None else now
        if not force and now < self._next_mode_check:
            return self._effective_mode
        self._next_mode_check = now + 5.0
        detected = self._detect_audio_mode()
        if detected != self._effective_mode:
            log.info("Auto audio_mode switched: %s -> %s", self._effective_mode, detected)
            self._effective_mode = detected
            if self.commands and self.mode in ("awake", "loading"):
                put_latest(self.commands, ("audio_mode", 0, detected))
            if self.mode in ("awake", "loading") and self.config.voice_backend == "classic":
                if detected == "speakers" and self.config.software_aec and not self._aec_on:
                    self._start_aec()
                elif detected == "headphones" and self._aec_on:
                    self._aec_on, self._aec, self._aec_ref = False, None, None
        return self._effective_mode

    def _state(self, state):
        if self.ui:
            self.ui.set_state(state)
        if state != self.ui_state:
            self.ui_state, self._state_since = state, time.monotonic()
            if self.bridge is not None:
                self.bridge.send({"type": "state", "state": state})
            if self._hardware is not None and self._hardware.connected:
                self._hardware.led_state(state, volume=min(1.0, float(self.current_volume or 0.0) / 1500.0))
        if self._ducker is not None:
            # Other apps are lowered while the user talks to Epsilon and while it answers.
            if state in ("listening", "thinking", "speaking"):
                self._ducker.duck("voice")
            else:
                self._ducker.restore("voice")

    def _chime(self, kind):
        if self.config.hud_chimes:
            from .chimes import play
            play(kind, self.config.output_device)

    def start(self, microphone=True, hotkeys=True):
        if self.config.auto_duck and self._ducker is None:
            try:
                from .ducking import Ducker
                self._ducker = Ducker(level=self.config.duck_level).start()
            except Exception:
                log.exception("Audio ducking unavailable")
        if self.config.smart_turn_detection and self.segmenter.turn_detector is None:
            from .turn import load
            self.segmenter.turn_detector = load(self.config)  # None -> fixed silence timeout, as before
        if self._watchers is None:
            from .proactive import Presence, WatcherService
            self._watchers = WatcherService(lambda text: self.control.put(("announce", text))).start()
            self._presence = Presence()
        if self.config.bridge_enabled and self.bridge is None:
            try:
                from .bridge import Bridge
                self.bridge = Bridge(self.config, self).start()
                threading.Thread(target=self._forward_phone_audio, daemon=True, name="epsilon-phone-audio").start()
            except Exception:
                log.exception("Phone bridge unavailable")
                self.bridge = None
        if self.config.tray_icon and self._tray is None:
            from .tray import Tray
            self._tray = Tray(self)
            if not self._tray.start():
                self._tray = None
        if getattr(self.config, "hud_cards_enabled", True) and self.ui is not None and self._hud is None:
            try:
                from .hud_cards import HudOverlay
                self._hud = HudOverlay(self.config, suppress_check=fullscreen_busy).start()
            except Exception:
                log.debug("Minimal HUD cards unavailable")
                self._hud = None
        if getattr(self.config, "screen_annotations_enabled", True) and self.ui is not None and self._annotator is None:
            try:
                from .annotator import ScreenAnnotator
                self._annotator = ScreenAnnotator(suppress_check=fullscreen_busy).start()
            except Exception:
                log.debug("Screen annotations overlay unavailable")
                self._annotator = None
        if getattr(self.config, "hardware_enabled", False) and self._hardware is None:
            try:
                from .hardware import HardwareBridge
                self._hardware = HardwareBridge(
                    port=getattr(self.config, "hardware_port", "auto"),
                    baud=getattr(self.config, "hardware_baud", 115200),
                    on_env=self._on_hardware_env,
                )
                self._hardware.connect()
            except Exception:
                log.debug("ESP32 hardware bridge unavailable")
                self._hardware = None
        if self._sentry is None:
            from .sentry import SentryMode
            self._sentry = SentryMode(on_alert=self._on_sentry_alert)
        thread = threading.Thread(target=self._loop, daemon=True, name="epsilon-supervisor")
        thread.start()
        self.threads.append(thread)
        if microphone:
            thread = threading.Thread(target=self._capture, daemon=True, name="epsilon-microphone")
            thread.start()
            self.threads.append(thread)
        if hotkeys:
            thread = threading.Thread(target=self._hotkeys, daemon=True)
            thread.start()
            self.threads.append(thread)

    def wake(self):
        self.control.put(("wake", None))

    def standby(self):
        self.control.put(("sleep", None))

    def submit(self, text):
        self.control.put(("text", text))

    def set_mic_muted(self, muted):
        """Tray 'Mute microphone': PC mic frames are dropped until unmuted (the phone and hotkeys still work)."""
        self.mic_muted = bool(muted)
        self.segmenter.reset()
        log.info("PC microphone %s", "muted" if self.mic_muted else "unmuted")

    def quit(self, restart=False):
        """Close Epsilon (tray Quit / Restart, Ctrl+Alt+Escape). restart: app.py starts a fresh copy afterwards."""
        self.restart_requested = bool(restart)
        self.closed.set()
        if self.ui:
            import pygame
            pygame.event.post(pygame.event.Event(pygame.QUIT))

    # ------------------------------------------------------------------ phone bridge
    # Bridge callbacks run on the bridge's event loop: they only enqueue; the supervisor loop does the work.
    def on_connected(self, on):
        self.control.put(("phone_connected", bool(on)))

    def on_text(self, text):
        self.control.put(("phone_text", text))

    def on_control(self, action):
        self.control.put(("phone_control", action))

    def on_sink(self, mode):
        self.control.put(("phone_sink", mode))

    def on_audio(self, frame):
        put_latest(self.phone_frames, ("audio", frame))

    def on_ptt(self, down):
        put_latest(self.phone_frames, ("ptt", bool(down)))

    def on_handsfree(self, on):
        put_latest(self.phone_frames, ("handsfree", bool(on)))

    def on_camera_frame(self, jpeg_b64, question=""):
        self.control.put(("phone_camera", {"jpeg": jpeg_b64, "question": question}))

    def on_drop(self, payload):
        self.control.put(("phone_drop", dict(payload or {})))

    def on_sentry_toggle(self):
        if self._sentry is None:
            from .sentry import SentryMode
            self._sentry = SentryMode(on_alert=self._on_sentry_alert)
        if self._sentry.armed:
            self._sentry.disarm()
        else:
            self._sentry.arm()
        return self._sentry.armed

    def _on_hardware_env(self, reading):
        from .world_state import WORLD_STATE
        WORLD_STATE.update("hardware_env", reading, source="esp32")

    def _on_sentry_alert(self, entry):
        msg = str(entry.get("message") or "Desk sentry triggered.")
        log.warning("Sentry alert: %s", msg)
        if self.bridge is not None:
            self.bridge.send({"type": "alert", "kind": "sentry", "message": msg})
        if self._hud is not None:
            self._hud.show({"kind": "alert", "title": "Sentry Alert", "body": msg, "ttl": 12.0, "icon": "shield",
                            "subtitle": time.strftime("Triggered at %H:%M:%S")}, force=True)
        if self._hardware is not None and self._hardware.connected:
            self._hardware.led_state("alert", volume=1.0)

    def _show_hud_card(self, payload, force=False):
        if self._hud is None or not isinstance(payload, dict):
            return
        from .hud_cards import card_payload  # already loaded: self._hud exists
        self._hud.show(card_payload(payload, getattr(self.config, "hud_card_duration_s", 8.0)), force=force)

    def control_overview(self):
        """Read-only status payload for the Jarvis Web Control Center (/api/control/overview)."""
        metrics = {}
        try:
            from .proactive import read_metrics
            metrics = read_metrics()
        except Exception:
            pass
        watchers = []
        try:
            from .proactive import Watchers
            watchers = Watchers().active()
        except Exception:
            pass
        reminders = []
        try:
            from .storage import read_json
            reminders = [r for r in read_json(ROOT / "reminders.json", []) if isinstance(r, dict) and not r.get("done")][:10]
        except Exception:
            pass
        workspaces = []
        try:
            from .workspaces import TabWorkspaces
            workspaces = TabWorkspaces().list_all()
        except Exception:
            pass
        workflows = []
        try:
            from .workflows import WorkflowManager
            workflows = WorkflowManager().list_all()
        except Exception:
            pass
        turns = [str(v)[:140] for k, _, v in list(self.history)[-15:] if k == "transcript"]
        return {
            "mode": self.mode,
            "state": self.ui_state,
            "sink": self.sink_mode,
            "phone_connected": self.phone_connected,
            "metrics": metrics,
            "watchers": watchers,
            "reminders": reminders,
            "workspaces": workspaces,
            "workflows": workflows,
            "hardware": self._hardware.status() if self._hardware is not None else {"connected": False},
            "sentry": self._sentry.status() if self._sentry is not None else {"armed": False, "recent_events": []},
            "focus": {"active": False},
            "recent_turns": turns[-8:],
        }

    def _forward_phone_audio(self):
        """Worker speech for the phone (its own multiprocessing queue, recreated per wake) -> WebSocket."""
        while not self.closed.is_set():
            source = self.phone_audio
            if source is None:
                time.sleep(0.05)
                continue
            try:
                message = source.get(timeout=0.1)
            except queue.Empty:
                continue
            except (OSError, ValueError, EOFError):
                time.sleep(0.05)  # closed by _sleep
                continue
            if self.bridge is not None:
                self.bridge.forward_audio(message)

    def _phone_command(self, kind, value, quick=True):
        """Control messages from the phone (supervisor loop thread). quick: standby commands may handle text."""
        now = time.monotonic()
        if kind == "phone_text" and quick and self.mode == "standby" and self._phone_standby(text=value):
            return
        if kind == "phone_connected":
            self.phone_connected = value
            if not value:
                self._phone_ptt, self._phone_handsfree = None, False
            if self.commands and self.mode in ("awake", "loading"):
                put_latest(self.commands, ("phone", 0, {"connected": value}))
        elif kind == "phone_text":
            if self.mode == "standby":
                log.info("Waking for a request from the phone")
                self._wake()
            if self.commands:
                advance(self.capture_id)
                self.playback_paused.clear()
                turn = advance(self.epoch)
                self.last_activity = now
                put_latest(self.commands, ("text", turn, {"text": value, "origin": "phone"}))
        elif kind == "phone_sink":
            self._set_sink(value)
        elif kind == "phone_drop" and isinstance(value, dict):
            from .drop import receive_from_phone
            ok, msg, _ = receive_from_phone(value)
            log.info("Phone drop: %s", msg)
            self._show_hud_card({"title": "Phone Drop", "body": msg, "kind": "drop" if ok else "alert",
                                 "icon": "download" if ok else "alert"})
        elif kind == "phone_camera" and isinstance(value, dict):
            import base64
            from .camera import PhoneCameraBuffer
            if self._phone_camera is None:
                self._phone_camera = PhoneCameraBuffer()
            try:
                raw_bytes = base64.b64decode(value.get("jpeg", ""), validate=False)
                self._phone_camera.put(raw_bytes)
            except Exception:
                raw_bytes = b""
            if raw_bytes:
                question = value.get("question") or "What am I showing you on my phone camera?"
                self._show_hud_card({"title": "Phone Camera", "body": "Frame received — analyzing…", "category": "vision",
                                     "icon": "camera", "duration_s": 4.0, "card_id": "phone-camera"})
                self._phone_command("phone_text", question, quick=False)
        elif kind == "phone_control":
            if value == "wake":
                self._wake()
            elif value == "standby":
                self._sleep()
            elif value == "stop" and self.mode == "awake":
                advance(self.capture_id)
                self.playback_paused.clear()
                advance(self.epoch)  # cancels the reply in progress, on the PC and the phone
                self._state("idle")
            elif value == "lock":
                log.info("Locking the PC (phone request)")
                ctypes.windll.user32.LockWorkStation()
            elif value == "screenshot":
                threading.Thread(target=self._send_screenshot, daemon=True).start()

    def _set_sink(self, mode):
        self.sink_mode = mode
        if self.commands and self.mode in ("awake", "loading"):
            put_latest(self.commands, ("sink", 0, mode))
        if self.bridge is not None:
            self.bridge.send({"type": "sink", "mode": mode})

    def _send_screenshot(self):
        try:
            import base64
            import io
            import mss
            from PIL import Image
            with mss.mss() as sct:
                monitor = next((m for m in sct.monitors[1:] if m.get("is_primary")), sct.monitors[1])
                shot = sct.grab(monitor)
            image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            image.thumbnail((1600, 1600))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=75)
            if self.bridge is not None:
                self.bridge.send({"type": "screenshot", "jpeg": base64.b64encode(buffer.getvalue()).decode("ascii")})
        except Exception:
            log.exception("Phone screenshot failed")

    def _phone_input(self, item):
        """Phone microphone: push-to-talk utterances, or hands-free frames segmented here like the PC mic."""
        kind, value = item
        now = time.monotonic()
        if kind == "handsfree":
            self._phone_handsfree = value
            self._phone_segmenter.reset()
            return
        if kind == "ptt":
            if value:
                self._phone_ptt = []
                self._phone_candidate = None
                self._phone_mic_until = now + 30.0
                self._phone_capture_flags = {"during_playback": bool(self.speaking or now < self.speaking_until),
                                             "echo_risk": False, "origin": "phone", "ptt": True}
                self.segmenter.reset()  # explicit phone PTT takes exclusive mic ownership
                if self.mode in ("awake", "loading"):  # barge-in: pause Epsilon on both devices
                    self._phone_candidate = begin_capture(self.capture_id, self.playback_paused)
                    self._state("listening")
            elif self._phone_ptt is not None:
                audio, self._phone_ptt = b"".join(self._phone_ptt), None
                self._phone_mic_until = now + 1.5
                if len(audio) >= 16000 * 2 * 0.3:
                    self._phone_utterance(audio, self._phone_candidate, self._phone_capture_flags)
                elif self._phone_candidate is not None:
                    try:  # a tap, not speech: resume the reply
                        from .core import finish_capture
                        finish_capture(self.capture_id, self._phone_candidate, self.playback_paused)
                    except Exception:
                        pass
                    self._state("speaking" if self.speaking else "idle")
            return
        if self._phone_ptt is not None:
            if len(self._phone_ptt) < 1100:  # 30 s cap
                self._phone_ptt.append(value)
            return
        if self._phone_handsfree and self.mode == "standby":
            self._phone_standby_handsfree(value)
            return
        if not self._phone_handsfree or self.mode != "awake":
            return
        if self.segmenter.active or now < self._pc_mic_until:
            # One active mic at a time: PC mic owns the current utterance.
            self._phone_segmenter.reset()
            return
        if self._phone_vad is None:
            from .vad import SpeechDetector
            self._phone_vad = SpeechDetector()
        during = bool(self.speaking or now < self.speaking_until)
        audio_mode = self._refresh_audio_mode(now)
        pc_speakers_playing = during and audio_mode == "speakers" and self.sink_mode != "phone"
        for start in range(0, len(value) - 959, 960):
            chunk = value[start:start + 960]
            onset, audio = self._phone_segmenter.feed(chunk, self._phone_vad.is_speech(chunk, 16000))
            if onset:
                self._phone_mic_until = now + 1.5
                self.segmenter.reset()
                self._phone_capture_flags = {"during_playback": during, "echo_risk": pc_speakers_playing,
                                             "origin": "phone", "audio_mode": audio_mode}
                if pc_speakers_playing:
                    self._phone_candidate = current(self.capture_id)
                else:
                    self._phone_candidate = begin_capture(self.capture_id, self.playback_paused)
                    self._state("listening")
            if self._phone_segmenter.active:
                self._phone_mic_until = now + 1.5
            if audio:
                self._phone_mic_until = now + 1.5
                self._phone_utterance(audio, self._phone_candidate, self._phone_capture_flags)

    def _phone_standby_handsfree(self, value):
        """Phone hands-free while in standby: like the PC mic, only speech addressed by name counts
        ("Epsilon, play some music", "Epsilon", "wake up"); other talk near the phone is ignored."""
        if self._command_rec is None or self.config.voice_backend != "classic":
            return
        if self._phone_vad is None:
            from .vad import SpeechDetector
            self._phone_vad = SpeechDetector()
        for start in range(0, len(value) - 959, 960):
            chunk = value[start:start + 960]
            _, audio = self._phone_segmenter.feed(chunk, self._phone_vad.is_speech(chunk, 16000))
            if audio and self.mode == "standby":
                self._phone_addressed(audio)

    def _phone_addressed(self, audio):
        frames = [audio[i:i + 960] for i in range(0, len(audio), 960)]
        if self._phone_wake_rec is None:
            self._phone_wake_rec = self._grammar_recognizer(list(self.config.wake_phrases) + ["[unk]"])
        rec = self._phone_wake_rec
        rec.Reset()
        results = [json.loads(rec.Result()) for frame in frames if rec.AcceptWaveform(frame)]
        results.append(json.loads(rec.FinalResult()))
        rec.Reset()
        phrases = sorted({normalize(p) for p in self.config.wake_phrases}, key=len, reverse=True)
        for result in results:
            text = normalize(result.get("text", ""))
            matched = next((p for p in phrases if text == p or text.startswith(p + " ")), None)
            words = result.get("result", [])[:len(matched.split())] if matched else []
            if matched and words and all(w.get("conf", 0) >= 0.7 for w in words):
                break
        else:
            return  # not addressed to Epsilon
        flags = {"during_playback": False, "echo_risk": False, "origin": "phone"}
        if matched.startswith("wake up") or not self._words_after(matched, frames):
            log.info("Waking for the phone (hands-free: %s)", matched)
            self._wake()
            return
        self._phone_utterance(audio, None, flags)  # standby quick path, or wake with this audio

    def _phone_utterance(self, audio, candidate, flags=None, quick=True):
        if self.mode == "standby" and quick and self._phone_standby(audio=audio, flags=flags):
            return  # "play some music" from the phone: handled without waking the GPU worker
        if self.mode == "standby":
            log.info("Waking for a request from the phone")
            self._wake()
        if not self.commands:
            return
        meta = dict(flags or {"origin": "phone"})
        meta.setdefault("origin", "phone")
        if candidate is None:
            candidate = begin_capture(self.capture_id, self.playback_paused)
        self.last_activity = time.monotonic()
        log.info("Phone segment candidate=%s duration_ms=%s during_playback=%s echo_risk=%s",
                 candidate, len(audio) // 32, bool(meta.get("during_playback")), bool(meta.get("echo_risk")))
        put_latest(self.commands, ("audio", candidate, {"pcm": audio, "epoch": current(self.epoch), **meta}))
        if not meta.get("echo_risk"):
            self._state("thinking")

    # ------------------------------------------------------------------ proactive
    def _deliver(self, kind, payload, wake=True):
        """Hands an announcement/briefing to the worker; from standby, wakes it first (if `wake`)."""
        if self.config.voice_backend == "personaplex":
            log.info("Proactive %s skipped: PersonaPlex is conversation-only", kind)
            return
        if self.mode == "awake" and self.commands:
            put_latest(self.commands, (kind, 0, payload))
            return
        self._pending = [p for p in self._pending if time.monotonic() - p[2] < 1200][-6:]
        self._pending.append((kind, payload, time.monotonic()))
        if self.mode == "standby" and wake:
            log.info("Waking to deliver a %s", kind)
            self._wake()

    def _flush_pending(self):
        pending, self._pending = self._pending, []
        for kind, payload, created in pending:
            if time.monotonic() - created < 1200 and self.commands:  # a 20-minute-old "welcome back" is stale
                put_latest(self.commands, (kind, 0, payload))

    def _check_presence(self, now):
        if self._presence is None or now < self._next_presence:
            return
        self._next_presence = now + 5
        from .proactive import user_idle_seconds
        if self._presence.update(user_idle_seconds()) != "return" or not self.config.morning_briefing:
            return
        log.info("User returned after %.0f minutes away", self._presence.away_for / 60)
        self._deliver("briefing", {"reason": "return"}, wake=self.config.briefing_auto_wake)

    def set_hidden(self, hidden):
        self.hidden = bool(hidden)
        if self.ui:
            self.ui.hide_ui_overlay() if self.hidden else self.ui.show_ui_overlay()
        log.info("Orb %s", "hidden (still awake)" if self.hidden else "shown")

    # ------------------------------------------------------------------ call audio (loopback)
    def _set_call(self, on):
        on = bool(on) and self.mode in ("awake", "loading")
        if on == self.call_enabled:
            return
        self.call_enabled = on
        self._call_segmenter.reset()
        if on:
            from .vad import SpeechDetector
            self._call_vad = SpeechDetector()
            self._call_thread = threading.Thread(target=self._capture_call, daemon=True, name="epsilon-call-audio")
            self._call_thread.start()
            log.info("Call listening on: transcribing the PC's audio output")
        else:
            self._call_vad = None
            log.info("Call listening off")

    def _capture_call(self):
        """Records the speaker's loopback at 48 kHz and hands 30 ms, 16 kHz mono frames to the supervisor loop."""
        import numpy as np
        import warnings
        try:
            import pythoncom
            pythoncom.CoInitializeEx(0)
        except Exception:
            pythoncom = None
        try:
            sc = _load_soundcard()
            warnings.filterwarnings("ignore", category=getattr(sc, "SoundcardRuntimeWarning", RuntimeWarning))
            name = self.config.call_audio_device
            speaker = sc.get_speaker(str(name)) if name not in (None, "") else sc.default_speaker()
            source = sc.get_microphone(id=str(speaker.name), include_loopback=True)
            log.info("Call audio source: %s", speaker.name)
            with source.recorder(samplerate=48000, channels=1, blocksize=1440) as recorder:
                while self.call_enabled and not self.closed.is_set():
                    data = recorder.record(numframes=1440)
                    mono = np.asarray(data, dtype=np.float32).reshape(-1)
                    usable = len(mono) - len(mono) % 3
                    if not usable:
                        continue
                    pcm = np.clip(mono[:usable].reshape(-1, 3).mean(axis=1), -1, 1)
                    put_latest(self.call_frames, (pcm * 32767).astype(np.int16).tobytes())
        except Exception:
            log.exception("Call audio capture failed; group mode continues with the microphone only")
            self.call_enabled = False
        finally:
            if pythoncom:
                pythoncom.CoUninitialize()

    def _capture_reference(self):
        """Speakers mode: record what the output device plays (WASAPI loopback) as the echo reference."""
        import numpy as np
        import warnings
        from .audio_dsp import downmix_48k_to_16k
        try:
            import pythoncom
            pythoncom.CoInitializeEx(0)
        except Exception:
            pythoncom = None
        try:
            sc = _load_soundcard()
            warnings.filterwarnings("ignore", category=getattr(sc, "SoundcardRuntimeWarning", RuntimeWarning))
            name = self.config.output_device
            speaker = sc.get_speaker(name) if isinstance(name, str) and name else sc.default_speaker()
            source = sc.get_microphone(id=str(speaker.name), include_loopback=True)
            log.info("Echo reference: %s", speaker.name)
            with source.recorder(samplerate=48000, channels=1, blocksize=480) as recorder:
                while self._aec_on and not self.closed.is_set():
                    reference = self._aec_ref
                    data = recorder.record(numframes=480)  # 10 ms keeps the reference fresh
                    if reference is not None:
                        reference.write(downmix_48k_to_16k(np.asarray(data, dtype=np.float32).reshape(-1)))
        except Exception:
            log.exception("Echo reference capture failed; speaker mode continues without echo cancellation")
            self._aec = None
        finally:
            if pythoncom:
                pythoncom.CoUninitialize()

    def _call_audio(self, frame):
        if not self.call_enabled or self.mode != "awake" or not self.commands or self._call_vad is None:
            return
        if self.speaking or time.monotonic() < self.speaking_until:
            # The loopback would hear Epsilon itself; ignore it while (and just after) it speaks.
            self._call_segmenter.reset()
            return
        import numpy as np
        for start in range(0, len(frame) - 959, 960):
            chunk = frame[start:start + 960]
            speech = self._call_vad.is_speech(chunk, 16000)
            _, audio = self._call_segmenter.feed(chunk, speech)
            if audio and len(audio) >= 16000:  # under half a second is rarely a request
                samples = np.frombuffer(audio, dtype=np.int16)
                if samples.size and float(np.sqrt(np.mean((samples / 32768.0) ** 2))) >= 0.003:
                    put_latest(self.commands, ("call_audio", 0, audio))

    def _wake(self):
        if self.mode != "standby":
            return
        self._end_aside()
        self._listen_for = self._wake_tail = None  # standby questions are moot once the full assistant is up
        if self._parked is not None and self._unpark():
            return
        self._release_parked("cold wake")
        from .worker import run_worker
        from .vad import SpeechDetector
        self._vad = SpeechDetector()
        advance(self.epoch)
        self.hidden = False
        self.commands, self.events = self.ctx.Queue(40 if self.config.voice_backend == "personaplex" else 8), self.ctx.Queue(128)
        if self.config.voice_backend == "personaplex":
            from .personaplex import preflight
            problem = preflight(self.config)
            if problem:
                log.error("PersonaPlex unavailable: %s", problem)
                for q in (self.commands, self.events):
                    q.close()
                self.commands = self.events = None
                self._vad = None
                return
            self._unload_model()  # Do not keep Qwen in VRAM alongside PersonaPlex.
            if hasattr(self, "_wake_model"):
                import vosk
                self._duplex_control = vosk.KaldiRecognizer(self._wake_model, 16000)
        audio_mode = self._refresh_audio_mode(force=True)
        if (self.config.voice_backend == "classic" and audio_mode == "speakers"
                and self.config.software_aec):
            self._start_aec()
        worker_config = self.config.dict()
        worker_config["audio_mode"] = audio_mode
        self.phone_audio = self.ctx.Queue(400) if self.bridge is not None else None
        self.process = self.ctx.Process(target=run_worker,
            args=(worker_config, self.commands, self.events, self.epoch,
                  self.capture_id, self.playback_paused, self.phone_audio), daemon=True)
        self.mode = "loading"
        if self.bridge is not None:
            self.bridge.send({"type": "mode", "mode": "loading"})
        self.load_started = self.last_activity = time.monotonic()
        self.segmenter.reset()
        self._state("booting")
        if self.ui:
            self.ui.show_ui_overlay()
        # Queued before start so the worker skips its "Yes, sir?" and goes straight to the news.
        self._flush_pending()
        self.process.start()
        log.info("Waking; worker PID %s", self.process.pid)

    def _start_aec(self):
        from .audio_dsp import EchoCanceller, ReferenceBuffer
        self._aec_ref, self._aec, self._aec_on = ReferenceBuffer(), EchoCanceller(), True
        threading.Thread(target=self._capture_reference, daemon=True, name="epsilon-echo-reference").start()

    # ------------------------------------------------------------------ warm standby (Phase 12)
    def _can_park(self):
        """standby_policy "balanced": a healthy classic worker going to sleep stays loaded for a short grace period,
        so waking again soon takes well under a second instead of reloading Whisper, TTS and the model (3-5 s plus
        ~10 s of TTS warm-up). Never while a fullscreen app or game wants the GPU."""
        return (self.config.standby_policy == "balanced" and self.config.standby_grace_seconds > 0
                and self.config.voice_backend == "classic" and self.mode == "awake" and not self.closed.is_set()
                and self.process is not None and self.process.is_alive() and not fullscreen_busy())

    def _unpark(self):
        """Wake the worker kept warm since the last sleep. False if it is gone (the caller then wakes cold)."""
        parked, self._parked = self._parked, None
        if not parked["process"].is_alive():
            self._parked = parked
            self._release_parked("worker exited")
            return False
        _drain(parked["events"])  # nothing it reported while parked matters now
        from .vad import SpeechDetector
        self._vad = SpeechDetector()
        advance(self.epoch)
        self.hidden = False
        self.process, self.commands, self.events, self.phone_audio = (
            parked["process"], parked["commands"], parked["events"], parked["phone_audio"])
        self.mode = "loading"
        audio_mode = self._refresh_audio_mode(force=True)
        if audio_mode == "speakers" and self.config.software_aec and not self._aec_on:
            self._start_aec()
        put_latest(self.commands, ("audio_mode", 0, audio_mode))  # headphones may have changed while parked
        if self.bridge is not None:
            self.bridge.send({"type": "mode", "mode": "loading"})
        self.load_started = self.last_activity = time.monotonic()
        self.segmenter.reset()
        self._state("booting")
        if self.ui:
            self.ui.show_ui_overlay()
        # Queued announcements are handed over on "ready" (as on a cold wake); they replace the greeting.
        put_latest(self.commands, ("unpark", current(self.epoch), {"greet": not self._pending}))
        log.info("Waking the warm worker (PID %s, parked %.0f s)", self.process.pid,
                 time.monotonic() - parked["since"])
        return True

    def _release_parked(self, reason, keep_chat_model=False):
        """Stop the warm worker and free VRAM. keep_chat_model: a standby command is about to use the chat model
        (its own keep_alive 0 call unloads it afterwards)."""
        parked, self._parked = self._parked, None
        if parked is None:
            return
        log.info("Warm standby over (%s): stopping worker PID %s", reason, parked["process"].pid)
        _stop_process(parked["process"], parked["commands"])
        self._unload_model(keep=(self.config.model,) if keep_chat_model else ())
        for q in (parked["commands"], parked["events"], parked["phone_audio"]):
            if q:
                q.cancel_join_thread()
                q.close()

    def _tend_parked(self, now):
        parked = self._parked
        if parked is None:
            return
        for kind, _, value in _drain(parked["events"]):
            if kind in ("error", "fatal"):
                log.info("%s (parked worker) %s", kind, value)
            if kind == "fatal":
                self._release_parked("worker error")
                return
        if not parked["process"].is_alive():
            self._release_parked("worker exited")
        elif now >= parked["until"]:
            self._release_parked(f"{self.config.standby_grace_seconds} s grace period ended")
        elif now >= parked["checked"] + 2:
            parked["checked"] = now
            if fullscreen_busy():
                self._release_parked("a fullscreen app or game started")

    def _unload_model(self, keep=()):
        url = self.config.ollama_url.rstrip("/") + "/api/generate"
        for model in dict.fromkeys(m for m in (self.config.model, self.config.vision_model) if m and m not in keep):
            try:
                data = json.dumps({"model": model, "keep_alive": 0}).encode()
                request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=10) as response:
                    response.read()
                log.info("Unloaded Ollama model %s", model)
            except Exception as exc:
                log.warning("Ollama unload of %s not confirmed: %s", model, exc)

    def _sleep(self, park=True):
        """park=False: a failed or exiting worker is never kept warm."""
        self._end_aside()
        if self.mode == "standby":
            return
        park = park and self._can_park()
        self.mode = "stopping"
        self._set_call(False)
        self._aec_on, self._aec, self._aec_ref = False, None, None
        self.hidden = False
        advance(self.capture_id)
        self.playback_paused.clear()
        advance(self.epoch)
        self.current_volume = 0.0
        self.busy = self.speaking = self.hold = False
        self._state("sleep")
        if self._hud is not None:  # worker-owned live cards end with the awake session; timers and sentry stay
            ended = ("caption", "live-camera", "phone-camera") + (() if park else ("recorder", "meeting-notes", "focus"))
            for card_id in ended:
                self._hud.clear(card_id)
        if self._annotator is not None:
            self._annotator.clear()
        self.segmenter.reset()
        self._vad = None
        self._duplex_control = None
        phone_audio, self.phone_audio = self.phone_audio, None
        if park:
            # Whisper, the voice and the model stay loaded but silent until the next wake or the grace period ends.
            put_latest(self.commands, ("park", current(self.epoch), None))
            now = time.monotonic()
            self._release_parked("replaced")  # never two warm workers
            self._parked = {"process": self.process, "commands": self.commands, "events": self.events,
                            "phone_audio": phone_audio, "since": now, "checked": now,
                            "until": now + self.config.standby_grace_seconds}
            log.info("Warm standby: worker PID %s stays loaded for up to %s s", self.process.pid,
                     self.config.standby_grace_seconds)
        else:
            if self.process:
                _stop_process(self.process, self.commands)
            self._unload_model()
            for q in (self.commands, self.events, phone_audio):
                if q:
                    q.cancel_join_thread()
                    q.close()
        self.process = None
        self.commands = self.events = None
        self._phone_ptt, self._phone_candidate = None, None
        self._phone_segmenter.reset()
        if self.bridge is not None:
            self.bridge.send({"type": "mode", "mode": "standby"})
        # Discard old microphone frames and any playback tail before rearming wake detection.
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                break
        if self._wake_recognizer:
            self._wake_recognizer.Reset()
        self.wake_audio.clear()
        self.wake_after = time.monotonic() + 0.8
        self._next_reminder_check = 0.0  # timers set while awake: plan their wake straight away
        self.mode = "standby"
        log.info("Standby: %s", "awake worker parked (warm)" if park else
                 "awake worker stopped; only wake listener and UI remain")

    def _capture(self):
        try:
            import sounddevice as sd
            def callback(indata, frames, time_info, status):
                put_latest(self.frames, bytes(indata))
            while not self.closed.is_set():
                try:
                    device = self.config.input_device
                    if device is not None:
                        try:
                            sd.query_devices(device, "input")
                        except (ValueError, sd.PortAudioError):
                            log.warning("Configured microphone unavailable; using Windows default input")
                            device = None
                    with sd.RawInputStream(samplerate=16000, blocksize=480, dtype="int16",
                                           channels=1, device=device, callback=callback) as stream:
                        self._stream = stream
                        log.info("Microphone: %s", sd.query_devices(stream.device)["name"])
                        while not self.closed.wait(0.5):
                            if not stream.active:
                                break
                except Exception as exc:
                    log.error("Microphone unavailable; retrying: %s", exc)
                    self.closed.wait(3)
                finally:
                    self._stream = None
        except Exception:
            log.exception("Audio capture failed; hotkey wake remains available")

    def _init_wake(self):
        import vosk
        vosk.SetLogLevel(-1)
        path = Path(self.config.wake_model)
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_dir():
            raise FileNotFoundError(f"Wake model missing: {path}. Run setup_epsilon.py.")
        self._wake_model = vosk.Model(str(path))
        grammar = list(self.config.wake_phrases) + ["[unk]"]
        self._wake_recognizer = vosk.KaldiRecognizer(self._wake_model, 16000, json.dumps(grammar))
        self._wake_recognizer.SetWords(True)
        if self.config.voice_backend != "classic":
            return
        if self.config.standby_suggestions or self.config.passive_offers:
            self._ambient_rec = vosk.KaldiRecognizer(self._wake_model, 16000)
            self._ambient_rec.SetWords(True)
        if self.config.standby_commands or self.config.passive_offers:
            self._command_rec = vosk.KaldiRecognizer(self._wake_model, 16000)
            self._command_rec.SetWords(True)
            tagalog = Path(self.config.standby_tagalog_model or ".")
            tagalog = tagalog if tagalog.is_absolute() else ROOT / tagalog
            if self.config.standby_tagalog_model and tagalog.is_dir():
                try:  # optional: Tagalog/Taglish commands, replies and self-talk
                    self._tl_model = vosk.Model(str(tagalog))
                    self._tl_rec = vosk.KaldiRecognizer(self._tl_model, 16000)
                    self._tl_rec.SetWords(True)
                    if self.config.passive_offers:
                        self._ambient_tl = vosk.KaldiRecognizer(self._tl_model, 16000)
                        self._ambient_tl.SetWords(True)
                    log.info("Tagalog standby model loaded")
                except Exception:
                    log.exception("Tagalog standby model unavailable")

    def _end_aside(self):
        if self._aside:
            if self._aside.is_alive():
                self._aside.terminate()
            self._aside.join(timeout=1)
            self._aside.close()
            self._aside = None
        self._aside_talking.clear()
        self._ambient_context.clear()
        if self._ambient_rec:
            self._ambient_rec.Reset()

    def _standby_listen(self, frame):
        now = time.monotonic()
        if self._aside and (not self._aside.is_alive() or now - self._aside_started > 55):
            self._end_aside()
        if not self._ambient_rec or self._aside_talking.is_set():
            return
        heard = []
        if self._ambient_rec.AcceptWaveform(frame):
            heard.append(json.loads(self._ambient_rec.Result()))
        if self._ambient_tl is not None and self._ambient_tl.AcceptWaveform(frame):
            heard.append(json.loads(self._ambient_tl.Result()))  # Tagalog/Taglish self-talk
        for result in heard:
            words = result.get("result", [])
            if len(words) >= 3 and sum(w.get("conf", 0) for w in words) / len(words) >= .78:
                self._overheard(now, result["text"], len(words))

    def _overheard(self, now, text, count):
        self._ambient_context.append((now, text))
        if self._offer(now, text):
            return
        if (self._aside or now < self._next_aside or count < 5 or not self.config.standby_suggestions
                or self._quiet_reason(now)):
            return
        from .standby import suggest_once
        from .standby_commands import situation
        self._drain_said(now)
        cooldown = self.config.suggestion_cooldown_minutes * 60
        recent = tuple(said for at, said in self._suggested if now - at <= cooldown)
        if self._said is None:
            self._said = self.ctx.Queue(8)
        context = "\n".join(s for t, s in self._ambient_context if now - t <= 60)
        self._aside = self.ctx.Process(target=suggest_once, args=(self.config, context, self.epoch, self._aside_talking,
                                                                  recent, self._said, situation()), daemon=True)
        self._aside_started = now
        self._next_aside = now + 90
        self._aside.start()

    def _drain_said(self, now):
        for _ in range(8):
            try:
                said = self._said.get_nowait() if self._said is not None else None
            except (queue.Empty, OSError, ValueError):
                return
            if not isinstance(said, str):
                return
            self._suggested.append((now, said))

    def _quiet_reason(self, now=None):
        """A call, a fullscreen game, a presentation or a routine's quiet mode: no unprompted standby speech
        (checked every 10 s)."""
        now = time.monotonic() if now is None else now
        if now - self._quiet_checked >= 10:
            from .routines import quiet_active
            from .standby_commands import quiet_reason
            why = "quiet mode" if quiet_active() else quiet_reason() if self.config.passive_quiet_apps else ""
            if why != self._quiet_why:
                log.info("Standby %s", f"staying quiet: {why}" if why else "may speak again")
            self._quiet_checked, self._quiet_why = now, why
        return self._quiet_why

    # ------------------------------------------------------------------ standby commands and offers (Phase 10)
    def _offer(self, now, text):
        """'I shouldn't forget to call the bank' -> offer a reminder; grumbling at an error in an editor -> offer help."""
        if not self.config.passive_offers or self._listen_for is not None or self._command is not None:
            return False
        from .standby_commands import PHRASES, TROUBLE, foreground_app, reminder_from, troubleshooting
        reminder = reminder_from(text)
        if reminder:
            key, kind, payload = "reminder:" + reminder[0].lower(), "reminder", {"what": reminder[0], "minutes": reminder[1]}
            cooldown = self.config.suggestion_cooldown_minutes * 60
        elif TROUBLE.search(text) and troubleshooting(text, foreground_app()):
            key, kind, payload, cooldown = "error", "error", {}, 600
        else:
            return False
        if now - self._offered.get(key, -1e9) < cooldown or self._quiet_reason(now):
            return False
        self._offered[key] = now
        log.info("Standby offer: %s", kind)
        self._say(PHRASES[kind + "_offer"], then=lambda: self._arm(kind, 10.0, **payload))
        return True

    @staticmethod
    def _transcribe(rec, frames):
        """Free-form Vosk pass over buffered frames -> (text, mean word confidence)."""
        rec.Reset()
        parts, confidences = [], []

        def take(raw):
            result = json.loads(raw)
            if result.get("text"):
                parts.append(result["text"])
            confidences.extend(w.get("conf", 0) for w in result.get("result", []))
        for frame in frames:
            if rec.AcceptWaveform(frame):
                take(rec.Result())
        take(rec.FinalResult())
        rec.Reset()
        return " ".join(parts).strip(), (sum(confidences) / len(confidences) if confidences else 0.0)

    def _standby_command(self, matched, frames):
        """'Epsilon, <request>' heard in standby. True: handled here without the GPU worker; False: wake as usual."""
        if (not self.config.standby_commands or self._command_rec is None or self._command is not None
                or matched.startswith("wake up") or not frames):
            return False
        from .standby_commands import CONFIDENT, quick_steps, standby_capable, strip_name
        text, confidence = self._transcribe(self._command_rec, frames)
        if self._tl_rec is not None:
            tagalog = self._transcribe(self._tl_rec, frames)
            if tagalog[1] > confidence:
                text, confidence = tagalog
        command, said = strip_name(text), text.split()
        if command == " ".join(said).strip(" ,.!?") and len(said) > len(matched.split()):
            # free-form Vosk misheard the name ("hey absalom, turn it down"); the wake grammar already placed it first
            command = " ".join(said[len(matched.split()):])
            text = matched + " " + command
        if not command:
            return False
        # "pause the music", "gaming mode", "set a ten minute timer": no model call
        quick = quick_steps(command, self.config.routines) if confidence >= CONFIDENT else None
        if quick is None and confidence >= CONFIDENT and not standby_capable(command):
            return False  # a question or anything else: the full assistant gets the same audio replayed
        self._start_command(frames, text, confidence, quick=quick)
        return True

    WAKE_GRACE = 1.5      # seconds after a bare "Epsilon" to wait for a command before waking (audio is kept)
    WAKE_TAIL_MAX = 8.0   # longest command accepted after the pause

    def _can_follow(self, matched):
        return bool(self.config.standby_commands and self._command_rec is not None
                    and self.config.voice_backend == "classic" and not matched.startswith("wake up"))

    def _words_after(self, matched, frames):
        text, _ = self._transcribe(self._command_rec, frames)
        return len(text.split()) > len(matched.split())

    def _follow_wake(self, frame, now):
        """After a bare wake word: speech within WAKE_GRACE is treated as the standby command; silence wakes."""
        tail = self._wake_tail
        tail["frames"].append(frame)
        rec = self._command_rec
        if rec.AcceptWaveform(frame):
            if json.loads(rec.Result()).get("text"):
                tail["speaking"], tail["until"] = True, now  # end of the command: decide now
        elif not tail["speaking"] and json.loads(rec.PartialResult()).get("partial"):
            tail["speaking"], tail["until"] = True, now + self.WAKE_TAIL_MAX
        if now < tail["until"]:
            return
        self._wake_tail = None
        rec.Reset()
        frames = tail["frames"]
        if tail["speaking"] and self._standby_command(tail["matched"], frames):
            return
        self._wake()
        if self.mode == "standby":
            self.wake_after = time.monotonic() + 2
            return
        for previous in frames:
            self._audio(previous)

    def _start_command(self, frames, text="", confidence=0.0, steps=None, reply=(), phone=None, quick=None):
        """phone: None for the PC mic, else {"text": ...} or {"audio", "flags"} from the paired phone (the
        authenticated owner: no voice ID; replies go to the phone; escalation re-sends the original request).
        quick: steps already understood by standby_commands.quick_steps (Phase 12 fast path)."""
        import os
        from . import standby_commands
        if self._command_out is None:
            self._command_out = self.ctx.Queue(8)
        trusted = phone is not None
        if quick and steps is None and all(s["action"] in standby_commands.INSTANT for s in quick):
            # Media keys, volume and lock: on a thread right here, no process spawn and no model (well under 0.3 s).
            for rec in (self._ambient_rec, self._ambient_tl):
                if rec is not None:
                    rec.Reset()
            job = _ThreadJob(standby_commands.run_quick, (quick, self._command_out, text))
            self._command = {"proc": job, "frames": list(frames), "tail": deque(maxlen=400),
                             "started": time.monotonic(), "confirmed": False, "phone": phone}
            job.start()
            log.info("Standby command started (instant: %s%s)", ", ".join(s["action"] for s in quick),
                     ", from the phone" if trusted else "")
            return
        if steps is None:
            target = standby_commands.handle
            args = (self.config, b"".join(frames), text, confidence, self._command_out, (os.getpid(),), trusted,
                    quick)
        else:
            target = standby_commands.run_confirmed
            args = (self.config, steps, b"".join(reply), self._command_out, (os.getpid(),), trusted)
        for rec in (self._ambient_rec, self._ambient_tl):
            if rec is not None:
                rec.Reset()  # the command was addressed to Epsilon: not overheard talk for suggestions
        # Its Whisper pass needs the VRAM a warm worker holds; the chat model stays loaded for its parse.
        self._release_parked("a standby command needs the GPU", keep_chat_model=True)
        process = self.ctx.Process(target=target, args=args, daemon=True)
        self._command = {"proc": process, "frames": list(frames), "tail": deque(maxlen=400),
                         "started": time.monotonic(), "confirmed": steps is not None, "phone": phone}
        process.start()
        log.info("Standby command started (%s%s)", "confirmed" if steps is not None else
                 ("quick, no model" if quick else f"confidence {confidence:.2f}"), ", from the phone" if trusted else "")

    def _tell_phone(self, text):
        if self.bridge is not None and text:
            self.bridge.send({"type": "transcript", "text": str(text)[:300]})

    def _phone_standby(self, text=None, audio=None, flags=None):
        """A phone request (typed or push-to-talk) while in standby: True when the quick path takes it."""
        if (not self.config.standby_commands or self.config.voice_backend != "classic"
                or self._command_rec is None and audio is not None):
            return False
        if self._command is not None:  # one at a time: "play music" then "louder" run in order, none is lost
            if len(self._phone_waiting) >= 3:
                return False
            self._phone_waiting.append({"text": text, "audio": audio, "flags": flags})
            self._tell_phone("Queued, sir.")
            return True
        from .standby_commands import CONFIDENT, quick_steps, reply_verdict, standby_capable, strip_name
        confidence, frames = 1.0, []
        if audio is not None:
            frames = [audio[i:i + 960] for i in range(0, len(audio), 960)]
            text, confidence = self._transcribe(self._command_rec, frames)
            if self._tl_rec is not None:
                tagalog = self._transcribe(self._tl_rec, frames)
                if tagalog[1] > confidence:
                    text, confidence = tagalog
        pending, self._phone_confirm = self._phone_confirm, None
        if pending is not None and time.monotonic() < pending["until"]:
            verdict = reply_verdict("confirm", text)
            if verdict == "yes":
                self._start_command([], steps=pending["steps"], phone={"text": text})
                return True
            if verdict == "no":
                self._tell_phone("Cancelled, sir.")
                return True
        command = strip_name(text)
        confident = audio is None or confidence >= CONFIDENT
        quick = quick_steps(command, self.config.routines) if command and confident else None
        if not command or (quick is None and (not standby_capable(command) or not confident)):
            # Not clearly a media/volume/power command (incl. "wake up"): wake at once, as before. Phone audio
            # never waits for the slow CPU Whisper pass; the awake worker's GPU Whisper hears it instead.
            return False
        phone = {"text": text} if audio is None else {"audio": audio, "flags": flags}
        self._start_command(frames, text, confidence, phone=phone, quick=quick)
        self._tell_phone("On it…")  # the result follows in a few seconds
        return True

    def _next_phone_request(self):
        """Runs the next phone request that arrived while a standby command was busy."""
        request = self._phone_waiting.popleft()
        if self.mode == "standby" and self._phone_standby(**request):
            return
        if request["audio"] is not None:
            self._phone_utterance(request["audio"], None, request["flags"], quick=False)
        else:
            self._phone_command("phone_text", request["text"], quick=False)

    def _poll_standby(self, now):
        self._drain_said(now)
        if self.mode == "standby" and now >= self._next_reminder_check:
            self._next_reminder_check = now + self._check_reminders()
        command = self._command
        if command is None:
            if self._phone_waiting:
                self._next_phone_request()
            return
        try:
            result = self._command_out.get_nowait()
        except (queue.Empty, OSError, ValueError):
            alive = command["proc"].is_alive()
            if alive and now - command["started"] < 90:
                return
            try:  # it may have just exited after reporting
                result = self._command_out.get(timeout=0.3)
            except (queue.Empty, OSError, ValueError):
                if alive:
                    command["proc"].terminate()
                result = {"status": "error", "error": "timeout" if alive else "no result"}
        self._command_done(command, result)

    def _command_done(self, command, result):
        from .standby_commands import PHRASES
        self._command = None
        self._next_reminder_check = 0.0  # it may have set a timer: schedule its wake now
        process = command["proc"]
        try:
            process.join(timeout=1)
            if process.is_alive():
                process.terminate()
                process.join(timeout=1)
            process.close()
        except (ValueError, OSError, AttributeError):
            pass
        status = result.get("status") if isinstance(result, dict) else "error"
        log.info("Standby command %s", {k: v for k, v in (result or {}).items() if k != "stage"})
        phrase = PHRASES.get(result.get("phrase") or "") if isinstance(result, dict) else None
        if self.mode != "standby":
            return  # woken meanwhile (hotkey, clap): the awake assistant has the floor
        if command.get("phone") is not None:
            self._phone_command_done(command, status, result, phrase)
            return
        if status == "done":
            if phrase:
                self._say(phrase)
            else:
                self._chime("done")
        elif status == "confirm" and phrase:
            steps = result.get("steps")
            self._say(phrase, then=lambda: self._arm("confirm", 12.0, steps=steps))
        elif status == "refused":
            self._say(phrase or PHRASES["unverified"])
        elif status == "ignored":
            pass
        elif command.get("confirmed"):
            self._say(PHRASES["failed"])
        else:  # needs the full assistant, or the quick path failed: wake and replay the same audio
            self._escalate(command)

    def _phone_command_done(self, command, status, result, phrase):
        """Standby command from the phone: the answer goes back to the phone as text; the PC stays silent."""
        from .standby_commands import PHRASES
        if status == "done":
            messages = [r.get("message", "") for r in result.get("results", []) if r.get("message")]
            self._tell_phone(phrase or " ".join(messages) or "Done, sir.")
        elif status == "confirm" and phrase:
            self._phone_confirm = {"steps": result.get("steps"), "until": time.monotonic() + 60}
            self._tell_phone(phrase.replace("Say confirm", "Type or say confirm"))
        elif status in ("refused", "ignored"):
            self._tell_phone(phrase or PHRASES["unverified"])
        elif command.get("confirmed"):
            self._tell_phone(PHRASES["failed"])
        else:  # needs the full assistant: wake and hand it the original phone request
            phone = command["phone"]
            log.info("Phone standby request needs the full assistant: waking")
            if "audio" in phone:
                self._phone_utterance(phone["audio"], None, phone.get("flags"), quick=False)
            else:
                self._phone_command("phone_text", phone["text"], quick=False)

    def _escalate(self, command):
        frames = list(command["frames"]) + list(command["tail"])
        log.info("Standby command needs the full assistant: waking")
        self._wake()
        if self.mode == "standby":
            return
        for frame in frames:
            self._audio(frame)

    def _say(self, text, then=None):
        """Speak a fixed phrase from standby: the real voice if the awake worker cached it, else the Windows voice."""
        self._phrase_until = time.monotonic() + 30

        def run():
            try:
                from .speech import cached_phrase
                found = cached_phrase(self.config, text)
                if found is not None:
                    import sounddevice as sd
                    samples, rate = found
                    with sd.OutputStream(samplerate=rate, channels=1, dtype="float32",
                                         device=self.config.output_device) as stream:
                        stream.write(samples.reshape(-1, 1))
                        stream.stop()  # let the buffer finish before closing
                else:
                    from .standby_commands import sapi_say
                    sapi_say(text)
            except Exception:
                log.exception("Standby voice failed")
            finally:
                self._phrase_until = time.monotonic() + 0.5
                if then is not None:
                    try:
                        then()
                    except Exception:
                        log.exception("Standby question could not listen for the answer")
        threading.Thread(target=run, daemon=True, name="epsilon-standby-voice").start()

    def _grammar_recognizer(self, words):
        import vosk
        rec = vosk.KaldiRecognizer(self._wake_model, 16000, json.dumps(words))
        rec.SetWords(True)
        return rec

    def _arm(self, kind, seconds, **payload):
        """Listen briefly for the answer to a standby question (no wake word needed)."""
        if self.mode != "standby":
            return
        from .standby_commands import CONFIRM_GRAMMAR, YES_NO_GRAMMAR
        rec = self._grammar_recognizer(CONFIRM_GRAMMAR if kind == "confirm" else YES_NO_GRAMMAR)
        self._listen_for = {"kind": kind, "rec": rec, "until": time.monotonic() + seconds, "frames": [], **payload}

    def _listen_reply(self, frame, now):
        listen = self._listen_for
        if now > listen["until"]:
            self._listen_for = None
            log.info("Standby %s question expired without an answer", listen["kind"])
            return
        listen["frames"].append(frame)
        if not listen["rec"].AcceptWaveform(frame):
            return
        from .standby_commands import reply_verdict
        result = json.loads(listen["rec"].Result())
        frames, listen["frames"] = listen["frames"], []
        sure = " ".join(w.get("word", "") for w in result.get("result", []) if w.get("conf", 0) >= 0.6)
        verdict = reply_verdict(listen["kind"], sure)
        if verdict is None and self._tl_rec is not None and listen["kind"] != "confirm":
            verdict = reply_verdict(listen["kind"], self._transcribe(self._tl_rec, frames)[0])  # "oo", "sige", "hindi"
        if verdict is None:
            return  # noise or something else: keep listening until the window closes
        self._listen_for = None
        self._answer(listen, verdict, frames)

    def _answer(self, listen, verdict, frames):
        from .standby_commands import PHRASES
        kind = listen["kind"]
        log.info("Standby %s answer: %s", kind, verdict)
        if kind == "confirm":
            if verdict == "yes" and listen.get("steps"):
                self._start_command([], steps=listen["steps"], reply=frames)
            else:
                self._say(PHRASES["cancelled"])
        elif verdict != "yes":
            return
        elif kind == "reminder":
            from .storage import Reminders
            Reminders(ROOT / "reminders.json").add(listen["what"], listen["minutes"])
            self._say(PHRASES["reminder_saved"])
        elif kind == "error":
            # Wakes into the cursor-crop vision path; an unverified "yes" gets the trust of an unverified voice.
            self._wake_request("What is this error?", "mic_unverified" if self.config.voice_id_enabled else "mic")

    def _wake_request(self, text, source="mic"):
        self._wake()
        if self.mode == "standby" or not self.commands:
            return
        turn = advance(self.epoch)
        put_latest(self.commands, ("text", turn, {"text": text, "origin": "pc", "source": source}))

    # Seconds before a reminder, timer or alarm is due that standby starts waking, so the worker is ready to say it
    # on time: a cold wake takes 3-5 s, a warm (parked) one well under one.
    WAKE_LEAD = {"cold": 6.0, "warm": 1.5}

    def _check_reminders(self):
        """Reminders, timers and alarms are spoken by the awake worker: wake once for each that falls due during
        standby. Returns the seconds until the next check: 30 when nothing is close, down to 1 as one approaches."""
        if self.config.voice_backend != "classic":
            return 30.0
        if self._command is not None or self._listen_for is not None:
            return 2.0  # a standby command or question is in progress: look again shortly
        lead = self.WAKE_LEAD["warm" if self._parked is not None else "cold"]
        try:
            from .storage import Reminders
            reminders = Reminders(ROOT / "reminders.json")
            due = [r for r in reminders.due(within=lead)
                   if "due:" + str(r.get("id")) not in self._offered
                   and time.time() - float(r.get("trigger_time", 0)) < 12 * 3600]  # not one missed long ago
            upcoming = reminders.next_trigger()
        except Exception:
            return 30.0
        if due:
            self._offered.update({"due:" + str(r.get("id")): time.monotonic() for r in due})
            kinds = {r.get("kind", "reminder") for r in due}
            log.info("A %s is due: waking to deliver it", "/".join(sorted(kinds)))
            self._wake()
            return 30.0
        if upcoming is None:
            return 30.0
        return max(1.0, min(30.0, upcoming - lead - time.time()))

    def _audio(self, frame):
        if self.mic_muted:
            return  # tray: microphone muted
        import numpy as np
        if self._clap is not None and time.monotonic() >= self.wake_after and (
                self.mode == "standby" or (self.mode == "awake" and self.hidden)):
            if self._clap.feed(frame):
                log.info("Double clap detected %s", self._clap.last)
                if self.mode == "standby":
                    self._chime("wake")
                    self._wake()
                    return
                self._chime("shown")
                self.set_hidden(False)
        if self.mode == "standby":
            now = time.monotonic()
            if now < self.wake_after or now < self._phrase_until:
                return  # just woke/slept, or Epsilon's own standby voice is playing
            if self._listen_for is not None:
                self._listen_reply(frame, now)  # "Say confirm to continue." / "Want me to set a reminder?"
                return
            if self._command is not None:
                self._command["tail"].append(frame)  # replayed if the command needs the full assistant
                return
            if self._wake_tail is not None:
                self._follow_wake(frame, now)  # "Epsilon ... play some music" said with a pause after the name
                return
            rec = self._wake_recognizer
            self.wake_audio.append(frame)
            final = rec.AcceptWaveform(frame)
            if self._ambient_rec and not final:
                self._standby_listen(frame)
            if not final:
                return  # A provisional word must not repeatedly load the GPU models.
            result = json.loads(rec.Result())
            text = normalize(result.get("text", ""))
            phrases = {normalize(p) for p in self.config.wake_phrases}
            matched = next((p for p in sorted(phrases, key=len, reverse=True)
                            if text == p or text.startswith(p + " ")), None)
            words = result.get("result", [])
            confident = bool(matched and len(words) >= len(matched.split()) and
                             all(w.get("conf", 0) >= 0.8 for w in words[:len(matched.split())]))
            if confident:
                log.info("Wake phrase accepted: %s", matched)
                buffered = list(self.wake_audio)
                self.wake_audio.clear()
                # The wake grammar can return just the name for "Epsilon ... play some music" (unknown words dropped
                # across a short pause), so check the buffered audio itself for words after the name.
                more = text != matched or (self._can_follow(matched) and self._words_after(matched, buffered))
                if more and self._standby_command(matched, buffered):
                    rec.Reset()
                    return  # "Epsilon, play some music": handled from standby, the GPU worker stays off
                if not more and self._can_follow(matched):
                    rec.Reset()
                    self._command_rec.Reset()
                    self._wake_tail = {"matched": matched, "frames": buffered, "until": now + self.WAKE_GRACE,
                                       "speaking": False}
                    return  # only the name so far: give a command a moment before waking the GPU worker
                self._wake()
                if self.mode == "standby":
                    rec.Reset()
                    self.wake_after = time.monotonic() + 2
                    return  # Preflight failed; do not recursively replay the wake phrase.
                # Replay only the short in-memory wake prefix through segmentation so
                # "Epsilon, open ..." survives startup as one utterance.
                for previous in buffered:
                    self._audio(previous)
            elif final:
                if self._ambient_rec:
                    self._standby_listen(frame)
                self.wake_audio.clear()
            return
        if self.mode not in ("awake", "loading"):
            return
        now = time.monotonic()
        # One active mic at a time: ignore PC mic while phone is actively talking or right after a phone capture.
        if (self.config.voice_backend != "personaplex"
                and (self._phone_ptt is not None or self._phone_segmenter.active or now < self._phone_mic_until)):
            if self.segmenter.active:
                self.segmenter.reset()
            return
        aec, reference = self._aec, self._aec_ref
        if aec is not None and reference is not None:
            # Speakers mode: subtract what the PC itself plays (Epsilon, music, a call) from the microphone.
            frame = aec.process(frame, reference.consume())
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768
        rms = float(np.sqrt(np.mean(samples*samples)))
        voiced = self._vad.is_speech(frame, 16000)
        if not voiced:
            self._noise.add(rms)
        speech = voiced and rms >= self._noise.gate(self.config.min_rms)
        if self.config.voice_backend == "personaplex":
            if self.mode != "awake":
                return  # Never queue stale microphone audio during model loading.
            from .core import is_sleep, is_stop
            if self._duplex_control and self._duplex_control.AcceptWaveform(frame):
                text = json.loads(self._duplex_control.Result()).get("text", "")
                if is_sleep(text) or is_stop(text):
                    self._sleep()
                    return
            if speech:
                self.last_activity = time.monotonic()
            try:
                self.commands.put_nowait(("pcm", current(self.epoch), frame))
            except queue.Full:
                log.error("PersonaPlex cannot keep up with live input; stopping instead of accumulating delay")
                self._sleep()
            return  # Continuous silence + speech, with no end-of-utterance gating or output pause.
        audio_mode = self._refresh_audio_mode(now)
        # Through open speakers, speech heard during playback (or its 0.5 s reverb tail) may be Epsilon itself.
        # It is captured without pausing the reply and judged after recognition: echo and, by default, anything
        # not addressed to Epsilon by name is dropped; a real barge-in then interrupts.
        during_playback = bool(self.speaking or now < self.speaking_until)
        echo_window = audio_mode == "speakers" and during_playback
        previous_frames = len(self.segmenter.frames)
        onset, audio = self.segmenter.feed(frame, speech)
        if onset:
            self._capture_flags = {"during_playback": during_playback, "echo_risk": echo_window,
                                   "origin": "pc", "audio_mode": audio_mode}
            self.current_volume = 0
            self.last_activity = now
            self._pc_mic_until = now + 1.0
            if echo_window:
                self.utterance_turn = current(self.capture_id)
                log.info("Speech candidate %s during speaker playback: reply continues pending recognition",
                         self.utterance_turn)
            else:
                self.utterance_turn = begin_capture(self.capture_id, self.playback_paused)
                self._state("listening")
                log.info("Speech candidate %s: playback paused pending recognition", self.utterance_turn)
        if self.segmenter.active:
            self.last_activity = now
            self._pc_mic_until = now + 1.0
        if audio:
            self._pc_mic_until = now + 1.0
            reason = "length" if (previous_frames + 1) * 30 >= self.config.max_utterance_seconds * 1000 else "silence"
            silence = self.segmenter.last_silence_ms / 1000 if reason == "silence" else 0
            self.audio_ended = {self.utterance_turn: now - silence}
            verdict = self.segmenter.last_verdict
            if reason == "silence" and verdict is not None:
                reason = "turn_complete" if verdict else "turn_waited"
            log.info("Speech segment candidate=%s duration_ms=%s end=%s silence_ms=%s", self.utterance_turn,
                     len(audio)//32, reason, round(silence * 1000))
            flags = getattr(self, "_capture_flags", {})
            put_latest(self.commands, ("audio", self.utterance_turn,
                                      {"pcm": audio, "epoch": current(self.epoch), **flags}))
            self.last_activity = now
            if not flags.get("echo_risk"):
                self._state("thinking")

    def _event(self, event):
        kind, turn, value = event
        self.history.append(event)
        if kind == "metric" and isinstance(value, dict):
            if value.get("recognized") and value.get("candidate") in self.audio_ended:
                self.reply_started = {turn + 1: self.audio_ended[value["candidate"]]}
            if "first_audio_at" in value and turn in self.reply_started:
                elapsed = time.monotonic() - self.reply_started.pop(turn)
                log.info("metric turn=%s %s", turn, {"end_of_speech_to_first_audio_ms": round(1000 * elapsed)})
        if kind in ("error", "fatal", "metric", "transcript", "plan", "tool", "tool_result"):
            log.info("%s turn=%s %s", kind, turn, value)
        if kind == "fatal":
            self._sleep(park=False)
            return
        if kind == "ready":
            self.mode = "awake"
            self.last_activity = time.monotonic()
            log.info("Awake worker ready in %.2fs", time.monotonic()-self.load_started)
            if not self.segmenter.active:
                self._state("idle")
            self._flush_pending()
            if self.bridge is not None and self.commands:
                put_latest(self.commands, ("phone", 0, {"connected": self.phone_connected}))
                put_latest(self.commands, ("sink", 0, self.sink_mode))
                self.bridge.send({"type": "mode", "mode": "awake"})
            return
        if kind == "sink":  # "switch to my phone" / "back to PC" (brain), spans turns
            self.sink_mode = value
            if self.bridge is not None:
                self.bridge.send({"type": "sink", "mode": value})
            return
        if kind == "hold":  # spans turns: background tasks and queued announcements keep Epsilon awake
            self.hold = bool(value)
            self.last_activity = time.monotonic()
            return
        if kind == "hud_card":
            self._show_hud_card(value)
            return
        if kind == "hud_dismiss":
            if self._hud is not None:
                self._hud.clear(value if isinstance(value, str) else None)
            return
        if kind == "annotate":
            if self._annotator is not None and isinstance(value, dict):
                self._annotator.show(value)
            return
        if kind == "annotate_clear":
            if self._annotator is not None:
                self._annotator.clear(value if isinstance(value, str) else None)
            return
        if kind == "drop_phone" and self.bridge is not None and isinstance(value, dict):
            self.bridge.send({"type": "drop", **value})
            return
        if kind == "sentry" and isinstance(value, bool):
            if self._sentry is None:
                from .sentry import SentryMode
                self._sentry = SentryMode(on_alert=self._on_sentry_alert)
            self._sentry.arm() if value else self._sentry.disarm()
            return
        if kind == "speaking" and not value and turn == getattr(self, "speaking_turn", None) and turn != current(self.epoch):
            # The reply that started speaking has ended (often because a newer turn cancelled it). Dropping
            # this stale event used to leave `speaking` stuck on, which muted call listening for good.
            self.speaking = False
            self.speaking_until = time.monotonic() + 0.5
            return
        if turn != current(self.epoch):
            return
        if kind == "speaking" and value:
            self.speaking_turn = turn
        if self.bridge is not None:
            if kind == "transcript":
                self.bridge.send({"type": "transcript", "text": str(value)[:300]})
            elif kind == "volume" and time.monotonic() - self._volume_sent > 0.066:  # ~15 updates a second
                self._volume_sent = time.monotonic()
                self.bridge.send({"type": "volume", "value": round(float(value or 0), 3)}, droppable=True)
        if kind == "volume":
            self.current_volume = value
        elif kind == "speaking":
            self.speaking = value
            if not value:
                self.speaking_until = time.monotonic() + 0.5
            if value:
                self.last_activity = time.monotonic()
                self._state("speaking")
            elif self.mode == "awake":
                self._state("idle")
        elif kind == "busy":
            self.busy = value
            if value:
                self.last_activity = time.monotonic()
            elif self.mode == "awake" and not self.segmenter.active and not self.playback_paused.is_set():
                self._state("idle")
        elif kind == "state":
            self._state(value)
        elif kind == "hidden":
            self.set_hidden(value)
        elif kind == "call":
            self._set_call(value)
        elif kind == "sleep":
            self._sleep()

    def _loop(self):
        try:
            self._init_wake()
            log.info("Standby listener ready")
            while not self.closed.is_set():
                try:
                    kind, value = self.control.get_nowait()
                    if kind == "wake":
                        self._wake()
                    elif kind == "sleep":
                        self._sleep()
                    elif kind == "text" and self.commands:
                        advance(self.capture_id)
                        self.playback_paused.clear()
                        turn = advance(self.epoch)
                        self.last_activity = time.monotonic()
                        put_latest(self.commands, ("text", turn, value))
                    elif kind == "announce":
                        self._deliver("announce", {"text": value, "cue": "alert"})
                    elif kind.startswith("phone_"):
                        self._phone_command(kind, value)
                except queue.Empty:
                    pass
                for _ in range(40):
                    try:
                        self._phone_input(self.phone_frames.get_nowait())
                    except queue.Empty:
                        break
                self._check_presence(time.monotonic())
                self._poll_standby(time.monotonic())
                self._tend_parked(time.monotonic())
                if self._sentry is not None and self._sentry.armed and time.monotonic() >= self._next_sentry:
                    self._next_sentry = time.monotonic() + 2.0
                    self._sentry.poll()
                if self.events:
                    for _ in range(30):
                        try:
                            self._event(self.events.get_nowait())
                            if self.events is None:
                                break
                        except queue.Empty:
                            break
                if self.process and not self.process.is_alive():
                    log.error("Awake worker exited; returning to standby")
                    self._sleep(park=False)
                startup_limit = self.config.personaplex_startup_seconds if self.config.voice_backend == "personaplex" else 180
                if self.mode == "loading" and time.monotonic()-self.load_started > startup_limit:
                    log.error("Model startup timed out")
                    self._sleep(park=False)
                if (self.mode == "awake" and self.config.idle_seconds and not self.busy and not self.hold
                        and time.monotonic()-self.last_activity > self.config.idle_seconds):
                    self._sleep()
                if (self._ducker is not None and self.ui_state == "thinking"
                        and time.monotonic() - self._state_since > 8):
                    self._ducker.restore("voice")  # a long task shouldn't keep the music down
                try:
                    self._audio(self.frames.get(timeout=0.03))
                except queue.Empty:
                    pass
                for _ in range(6):
                    try:
                        self._call_audio(self.call_frames.get_nowait())
                    except queue.Empty:
                        break
        except Exception:
            log.exception("Supervisor stopped unexpectedly")
            self.closed.set()
        finally:
            self._sleep(park=False)
            self._release_parked("quitting")

    def _hotkeys(self):
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self.hotkey_thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        registered = []
        try:
            registered = self._register_hotkeys()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312:
                    if msg.wParam == 1:
                        self.wake() if self.mode == "standby" else self.standby()
                    elif msg.wParam == 3:
                        if self.mode != "standby":  # Ctrl+Alt+H: hide/show the orb, staying awake
                            self._chime("shown" if self.hidden else "hidden")
                            self.set_hidden(not self.hidden)
                    else:
                        self.quit()
                        break
        finally:
            for identifier in registered:
                user32.UnregisterHotKey(None, identifier)

    def _register_hotkeys(self, register=register_hotkey):
        """Ctrl+Alt+<wake key> (falling back to wake_hotkey_fallback when another app owns it), Ctrl+Alt+Escape
        and Ctrl+Alt+H. Returns the registered ids; self.wake_hotkey is the working wake combination or ''."""
        registered, self.wake_hotkey = [], ""
        wake_vk = hotkey_vk(self.config.wake_hotkey_key)
        if wake_vk is None:
            log.warning("wake_hotkey_key %r isn't Space, a letter, a digit or F1-F24; using Space",
                        self.config.wake_hotkey_key)
            wake_vk = 0x20
        candidates = [wake_vk]
        fallback = hotkey_vk(self.config.wake_hotkey_fallback)
        if fallback is not None and fallback not in (wake_vk, 0x1B, 0x48):
            candidates.append(fallback)
        for vk in candidates:
            ok, error = register(1, vk)
            if ok:
                registered.append(1)
                self.wake_hotkey = "Ctrl+Alt+" + hotkey_label(vk)
                if vk != wake_vk:
                    log.warning("Wake/standby hotkey is %s because Ctrl+Alt+%s is taken. Set wake_hotkey_key in "
                                "epsilon.json to choose another key.", self.wake_hotkey, hotkey_label(wake_vk))
                break
            if error == ERROR_HOTKEY_ALREADY_REGISTERED:
                log.warning("Ctrl+Alt+%s is already used by another app (Win32 error 1409)", hotkey_label(vk))
            else:
                log.warning("Ctrl+Alt+%s unavailable (Win32 error %d)", hotkey_label(vk), error)
        if not self.wake_hotkey:
            log.warning("No wake/standby hotkey: say the wake word, double clap, or set wake_hotkey_key")
        for identifier, vk in ((2, 0x1B), (3, 0x48)):
            ok, error = register(identifier, vk)
            if ok:
                registered.append(identifier)
            else:
                log.warning("Ctrl+Alt+%s unavailable (Win32 error %d)", hotkey_label(vk), error)
        return registered

    def close(self):
        self.closed.set()
        if self._tray is not None:
            self._tray.stop()
        if self._watchers is not None:
            self._watchers.stop()
        if self._hud is not None:
            self._hud.close()
        if self._annotator is not None:
            self._annotator.close()
        if self._hardware is not None:
            self._hardware.close()
        if self.bridge is not None:
            self.bridge.stop()
        if self.hotkey_thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.hotkey_thread_id, 0x0012, 0, 0)
        for thread in self.threads:
            thread.join(timeout=20)
        if self._ducker is not None:
            self._ducker.close()
