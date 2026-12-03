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

    def _state(self, state):
        if self.ui:
            self.ui.set_state(state)

    def start(self, microphone=True, hotkeys=True):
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
            import soundcard as sc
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
        self.process = self.ctx.Process(target=run_worker,
            args=(self.config.dict(), self.commands, self.events, self.epoch,
                  self.capture_id, self.playback_paused), daemon=True)
        self.mode = "loading"
        self.load_started = self.last_activity = time.monotonic()
        self.segmenter.reset()
        self._state("booting")
        if self.ui:
            self.ui.show_ui_overlay()
        self.process.start()
        log.info("Waking; worker PID %s", self.process.pid)

    def _unload_model(self):
        url = self.config.ollama_url.rstrip("/") + "/api/generate"
        for model in dict.fromkeys(m for m in (self.config.model, self.config.vision_model) if m):
            try:
                data = json.dumps({"model": model, "keep_alive": 0}).encode()
                request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=10) as response:
                    response.read()
                log.info("Unloaded Ollama model %s", model)
            except Exception as exc:
                log.warning("Ollama unload of %s not confirmed: %s", model, exc)

    def _sleep(self):
        self._end_aside()
        if self.mode == "standby":
            return
        self.mode = "stopping"
        self._set_call(False)
        self.hidden = False
        advance(self.capture_id)
        self.playback_paused.clear()
        advance(self.epoch)
        self.current_volume = 0.0
        self.busy = self.speaking = False
        self._state("sleep")
        self.segmenter.reset()
        self._vad = None
        self._duplex_control = None
        if self.process:
            if self.process.is_alive():
                put_latest(self.commands, ("shutdown", current(self.epoch), None))
                self.process.join(timeout=2)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(timeout=3)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=2)
            self.process.close()
            self.process = None
        self._unload_model()
        for q in (self.commands, self.events):
            if q:
                q.cancel_join_thread()
                q.close()
        self.commands = self.events = None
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
        self.mode = "standby"
        log.info("Standby: awake worker stopped; only wake listener and UI remain")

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
        if self.config.standby_suggestions and self.config.voice_backend == "classic":
            self._ambient_rec = vosk.KaldiRecognizer(self._wake_model, 16000)
            self._ambient_rec.SetWords(True)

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
        if not self._ambient_rec or self._aside_talking.is_set() or not self._ambient_rec.AcceptWaveform(frame):
            return
        result = json.loads(self._ambient_rec.Result())
        words = result.get("result", [])
        if len(words) < 3 or sum(w.get("conf", 0) for w in words) / len(words) < .78:
            return
        text = result["text"]
        self._ambient_context.append((now, text))
        if self._aside or now < self._next_aside or len(words) < 5:
            return
        from .standby import suggest_once
        context = "\n".join(s for t, s in self._ambient_context if now - t <= 60)
        self._aside = self.ctx.Process(target=suggest_once, args=(self.config, context, self.epoch, self._aside_talking), daemon=True)
        self._aside_started = now
        self._next_aside = now + 90
        self._aside.start()

    def _audio(self, frame):
        import numpy as np
        if self._clap is not None and time.monotonic() >= self.wake_after and (
                self.mode == "standby" or (self.mode == "awake" and self.hidden)):
            if self._clap.feed(frame):
                log.info("Double clap detected %s", self._clap.last)
                if self.mode == "standby":
                    self._wake()
                    return
                self.set_hidden(False)
        if self.mode == "standby":
            if time.monotonic() < self.wake_after:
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
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768
        rms = float(np.sqrt(np.mean(samples*samples)))
        speech = self._vad.is_speech(frame, 16000) and rms >= self.config.min_rms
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
        # Until reference-audio AEC is available, speaker mode is explicitly
        # half duplex. Loudness alone cannot distinguish the speaker from a user.
        if self.config.audio_mode == "speakers" and (self.speaking or time.monotonic() < self.speaking_until):
            self.segmenter.reset()
            self.playback_paused.clear()
            return
        previous_frames = len(self.segmenter.frames)
        onset, audio = self.segmenter.feed(frame, speech)
        if onset:
            self.utterance_turn = begin_capture(self.capture_id, self.playback_paused)
            self.current_volume = 0
            self.last_activity = time.monotonic()
            self._state("listening")
            log.info("Speech candidate %s: playback paused pending recognition", self.utterance_turn)
        if self.segmenter.active:
            self.last_activity = time.monotonic()
        if audio:
            reason = "length" if (previous_frames + 1) * 30 >= self.config.max_utterance_seconds * 1000 else "silence"
            self.audio_ended = {self.utterance_turn: time.monotonic() - (self.config.silence_ms / 1000 if reason == "silence" else 0)}
            log.info("Speech segment candidate=%s duration_ms=%s end=%s", self.utterance_turn, len(audio)//32, reason)
            put_latest(self.commands, ("audio", self.utterance_turn,
                                      {"pcm": audio, "epoch": current(self.epoch)}))
            self.last_activity = time.monotonic()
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
            self._sleep()
            return
        if kind == "ready":
            self.mode = "awake"
            self.last_activity = time.monotonic()
            log.info("Awake worker ready in %.2fs", time.monotonic()-self.load_started)
            if not self.segmenter.active:
                self._state("idle")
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
                except queue.Empty:
                    pass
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
                    self._sleep()
                startup_limit = self.config.personaplex_startup_seconds if self.config.voice_backend == "personaplex" else 180
                if self.mode == "loading" and time.monotonic()-self.load_started > startup_limit:
                    log.error("Model startup timed out")
                    self._sleep()
                if (self.mode == "awake" and self.config.idle_seconds and not self.busy
                        and time.monotonic()-self.last_activity > self.config.idle_seconds):
                    self._sleep()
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
            self._sleep()

    def _hotkeys(self):
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self.hotkey_thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        registered = []
        try:
            wake_key = self.config.wake_hotkey_key.upper()
            wake_vk = ord(wake_key) if re.fullmatch("[A-Z0-9]", wake_key) else 0x20
            for identifier, key in ((1, wake_vk), (2, 0x1B), (3, 0x48)):
                if user32.RegisterHotKey(None, identifier, 0x4003, key):
                    registered.append(identifier)
                else:
                    label = {0x20: "Space", 0x1B: "Escape"}.get(key, chr(key))
                    log.warning("Ctrl+Alt+%s unavailable (Win32 error %d)", label, ctypes.windll.kernel32.GetLastError())
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == 0x0312:
                    if msg.wParam == 1:
                        self.wake() if self.mode == "standby" else self.standby()
                    elif msg.wParam == 3:
                        if self.mode != "standby":  # Ctrl+Alt+H: hide/show the orb, staying awake
                            self.set_hidden(not self.hidden)
                    else:
                        self.closed.set()
                        if self.ui:
                            import pygame
                            pygame.event.post(pygame.event.Event(pygame.QUIT))
                        break
        finally:
            for identifier in registered:
                user32.UnregisterHotKey(None, identifier)

    def close(self):
        self.closed.set()
        if self.hotkey_thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.hotkey_thread_id, 0x0012, 0, 0)
        for thread in self.threads:
            thread.join(timeout=20)
