"""Awake-only recognition and cancellable, bounded TTS playback (Kokoro, Piper, or Pocket-TTS).

Playback goes to an audio sink per turn: the PC speakers/headphones, the paired phone (streamed through the
supervisor's bridge), or both. In follow_me mode a reply plays on the device the request came from."""
from collections import defaultdict, deque, OrderedDict
import hashlib
from pathlib import Path
import queue
import threading
import time
import re
import numpy as np
from .core import ROOT, Cancelled, check, current

CHIME_PREFIX = "\x00chime:"
PHONE_LEAD = 0.25  # seconds of audio kept buffered ahead on the phone


def _load_kokoro(config):
    """Returns (synthesize(text, stop=None) -> iterator of float32 arrays, sample_rate)."""
    import torch
    from kokoro import KPipeline
    torch.set_num_threads(config.cpu_threads)
    lang = config.voice[0] if config.voice[:1] in ("a", "b") else "a"  # b* voices are British
    try:
        pipeline = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M", device=config.tts_device)
    except RuntimeError:
        if config.tts_device == "cpu":
            raise
        pipeline = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M", device="cpu")

    def synthesize(text, stop=None):
        with torch.inference_mode():
            for _, _, audio in pipeline(text, voice=config.voice, speed=config.voice_speed):
                if stop is not None and stop.is_set():
                    break
                yield (audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio)).astype(np.float32)
    return synthesize, 24000


def _load_piper(config):
    """Piper VITS voice (e.g. the community Jarvis model). Runs on CPU via ONNX Runtime."""
    from piper import PiperVoice, SynthesisConfig
    path = Path(config.piper_model)
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        raise FileNotFoundError(f"Piper voice missing: {path}")
    voice = PiperVoice.load(str(path))
    syn = SynthesisConfig(length_scale=1.0 / max(0.5, config.voice_speed),
                          noise_scale=config.piper_noise_scale, noise_w_scale=config.piper_noise_w)

    def synthesize(text, stop=None):
        for chunk in voice.synthesize(text, syn_config=syn):
            if stop is not None and stop.is_set():
                break
            yield np.asarray(chunk.audio_float_array, dtype=np.float32)
    return synthesize, voice.config.sample_rate


def _load_pocket(config):
    """Kyutai Pocket-TTS: 24 kHz CPU streaming + zero-shot voice cloning from a WAV/safetensors prompt."""
    import torch
    from pocket_tts import TTSModel, export_model_state
    from pocket_tts.utils.utils import _ORIGINS_OF_PREDEFINED_VOICES
    torch.set_num_threads(min(2, max(1, config.cpu_threads)))
    model = TTSModel.load_model(temp=config.pocket_temp, quantize=config.pocket_quantize)
    voice_ref = str(config.pocket_voice).strip()
    if voice_ref in _ORIGINS_OF_PREDEFINED_VOICES:
        voice_state = model.get_state_for_audio_prompt(voice_ref)
    else:
        path = Path(voice_ref)
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            raise FileNotFoundError(
                f"Pocket-TTS voice clip missing: {path}. "
                "Drop a clean 5-15s WAV clip there or set pocket_voice to a built-in name like 'george'."
            )
        if path.suffix.lower() == ".safetensors":
            voice_state = model.get_state_for_audio_prompt(path)
        else:
            if not model.has_voice_cloning:
                raise PermissionError(
                    "Pocket-TTS voice-cloning weights aren't cached yet. "
                    "Accept terms at https://huggingface.co/kyutai/pocket-tts and run "
                    "`.venv\\Scripts\\python.exe tests\\voice_preview.py pocket` once while online."
                )
            cache = path.with_suffix(".pocket.safetensors")
            if cache.is_file() and cache.stat().st_mtime >= path.stat().st_mtime:
                voice_state = model.get_state_for_audio_prompt(cache)
            else:
                voice_state = model.get_state_for_audio_prompt(path, truncate=True)
                try:
                    export_model_state(voice_state, cache)
                except OSError:
                    pass

    def synthesize(text, stop=None):
        for chunk in model.generate_audio_stream(voice_state, text, copy_state=True, stop=stop):
            if stop is not None and stop.is_set():
                break
            yield chunk.detach().cpu().numpy().astype(np.float32)
    return synthesize, model.sample_rate


def _expected_rate(config):
    """Known before the voice model loads, so cached phrases can play while it is still loading."""
    if config.tts_backend == "piper":
        try:
            import json
            path = Path(config.piper_model)
            path = path if path.is_absolute() else ROOT / path
            return int(json.loads(Path(str(path) + ".json").read_text(encoding="utf-8"))["audio"]["sample_rate"])
        except (OSError, ValueError, KeyError):
            return 22050
    return 24000  # Pocket-TTS and Kokoro


CACHE_DIR = ROOT / "models" / "voices" / "cache"


def voice_key(config):
    """Identifies the configured voice in phrase-cache file names (a new voice never replays old audio)."""
    voice_id = {"piper": config.piper_model,
                "pocket": f"{config.pocket_voice}|{config.pocket_temp}|{config.pocket_quantize}"}.get(
        config.tts_backend, config.voice)
    key = f"{config.tts_backend}|{voice_id}|{config.voice_speed}|{_expected_rate(config)}"
    if config.tts_backend in {"piper", "pocket"}:
        ref = ROOT / (config.pocket_voice if config.tts_backend == "pocket" else config.piper_model)
        if ref.is_file():
            stat = ref.stat()
            key += f"|{stat.st_size}|{stat.st_mtime_ns}"
    return key


def cache_path(key, text, folder=CACHE_DIR):
    digest = hashlib.sha1(f"{key}|{text}".encode("utf-8")).hexdigest()[:20]
    return Path(folder) / f"{digest}.npy"


def cached_phrase(config, text):
    """(float32 samples, rate) of a phrase the awake worker already synthesized in this voice, else None.
    Lets the standby supervisor answer in the real voice without loading a TTS model."""
    path = cache_path(voice_key(config), text, CACHE_DIR)
    if not path.is_file():
        return None
    try:
        return np.load(path).astype(np.float32, copy=False), _expected_rate(config)
    except (OSError, ValueError):
        return None


class Speech:
    def __init__(self, config, epoch, emit, playback_paused=None, phone_out=None):
        self.config, self.epoch, self.emit = config, epoch, emit
        self.playback_paused = playback_paused
        self.phone_out = phone_out          # multiprocessing queue to the supervisor's phone bridge
        self.phone_ready = False            # a phone client is connected
        self.sink_mode = getattr(config, "audio_sink", "follow_me")
        self.origins = OrderedDict()        # turn -> "pc" | "phone" (where the request came from)
        self.spoken_log = deque(maxlen=16)  # (monotonic time, text) of phrases as they start playing
        # The voice model loads (and warms up) in the background: listening and cached phrases
        # don't wait for it, and only freshly synthesized speech does.
        self.synthesize = None
        self.model_ready = threading.Event()
        self.synth_lock = threading.Lock()
        self.rate = _expected_rate(config)
        self.block = self.rate // 50  # 20 ms playback blocks keep interruption responsive
        self.text = queue.Queue(maxsize=8)
        self.audio = queue.Queue(maxsize=12)
        self.local = threading.local()
        self.lock = threading.Lock()
        self.pending = defaultdict(int)
        self.delivered = defaultdict(list)
        self.partial = {}
        self.closed = threading.Event()
        self.speaking = False
        # Short fixed phrases ("Right away, sir.") are synthesized once and replayed instantly.
        self.voice_key = voice_key(config)
        self.cache_dir = CACHE_DIR
        self.memory = OrderedDict()
        self.warm_list = []
        self.threads = [threading.Thread(target=self._load, daemon=True),
                        threading.Thread(target=self._synth, daemon=True),
                        threading.Thread(target=self._play, daemon=True)]
        for thread in self.threads:
            thread.start()

    def _load(self):
        started = time.monotonic()
        loader = {"piper": _load_piper, "pocket": _load_pocket}.get(self.config.tts_backend, _load_kokoro)
        try:
            synthesize, rate = loader(self.config)
        except Exception as exc:  # never leave the assistant mute
            self.emit("error", current(self.epoch), f"{self.config.tts_backend} voice unavailable, using Kokoro: {exc}")
            try:
                synthesize, rate = _load_kokoro(self.config)
                self.voice_key = f"kokoro|{self.config.voice}|{self.config.voice_speed}|{rate}"
                self.memory.clear()
            except Exception as fallback:
                self.emit("error", current(self.epoch), f"No voice available: {fallback}")
                return
        if rate != self.rate:  # unexpected rate: keep playback correct (cache keys include the rate)
            self.rate, self.block = rate, rate // 50
            self.voice_key += f"|effective-rate={rate}"
            self.memory.clear()
        self.synthesize = synthesize
        self.model_ready.set()
        self.emit("metric", current(self.epoch), {"tts_loaded_ms": round((time.monotonic() - started) * 1000)})
        # The first synthesis of a process is ~3x slower; pay that now instead of on the first reply.
        with self.synth_lock:
            try:
                for _ in synthesize("Ready."):
                    if self.closed.is_set():
                        break
            except Exception:
                pass
        self.emit("metric", current(self.epoch), {"tts_warm_ms": round((time.monotonic() - started) * 1000)})

    def _wait_for_model(self, turn):
        ready = getattr(self, "model_ready", None)
        while ready is not None and not ready.wait(0.05):
            check(self.epoch, turn)
            if self.closed.is_set():
                raise Cancelled()

    def bind(self, turn):
        self.local.turn = turn

    # ------------------------------------------------------------------ audio sinks
    def set_origin(self, turn, origin):
        """Remember which device a request came from, so follow_me answers on that device."""
        origins = getattr(self, "origins", None)
        if origins is None:
            return
        origins[turn] = "phone" if origin == "phone" else "pc"
        while len(origins) > 64:
            origins.popitem(last=False)

    def sinks(self, turn):
        mode = getattr(self, "sink_mode", "pc")
        target = getattr(self, "origins", {}).get(turn, "pc") if mode == "follow_me" else mode
        if target in ("phone", "both") and not (getattr(self, "phone_ready", False) and getattr(self, "phone_out", None)):
            target = "pc"  # no phone connected: never go silent
        return {"pc": {"pc"}, "phone": {"phone"}}.get(target, {"pc", "phone"})

    def _to_phone(self, message):
        out = getattr(self, "phone_out", None)
        if out is None:
            return
        from .core import put_latest
        put_latest(out, message)

    def recent_text(self, seconds=10.0):
        """What Epsilon has been saying recently (for recognizing its own voice picked up by the mic)."""
        now = time.monotonic()
        parts = [text for at, text in list(getattr(self, "spoken_log", ())) if now - at <= seconds]
        with self.lock:
            parts += list(self.partial.values())
        return " ".join(parts)

    def enqueue_chime(self, kind, turn=None):
        """A short synthesized cue through the normal pipeline (so it is cancellable and follows the sink)."""
        if not getattr(self.config, "hud_chimes", True):
            return
        turn = getattr(self.local, "turn", current(self.epoch)) if turn is None else turn
        check(self.epoch, turn)
        with self.lock:
            self.pending[turn] += 1
        try:
            self._put(self.text, (turn, CHIME_PREFIX + kind), turn)
        except Cancelled:
            self._done(turn)
            raise

    def enqueue_sentence(self, text, turn=None):
        turn = getattr(self.local, "turn", current(self.epoch)) if turn is None else turn
        check(self.epoch, turn)
        text = re.sub(r"[*#`_~]", "", str(text)).strip()
        if not text:
            return
        # Bound each synthesis request even when a report has no punctuation.
        # Keep words intact and cancellation/backpressure active between chunks.
        if len(text) > 320:
            import textwrap
            for chunk in textwrap.wrap(text, width=320, break_long_words=False, break_on_hyphens=False):
                if chunk == text:  # a single long token cannot be split at a word boundary
                    break
                self.enqueue_sentence(chunk, turn)
            else:
                return
        with self.lock:
            self.pending[turn] += 1
        try:
            self._put(self.text, (turn, text), turn)
        except Cancelled:
            self._done(turn)
            raise

    def _put(self, q, item, turn):
        while not self.closed.is_set():
            check(self.epoch, turn)
            try:
                q.put(item, timeout=0.05)
                return
            except queue.Full:
                continue
        raise Cancelled()

    def _done(self, turn):
        with self.lock:
            self.pending[turn] = max(0, self.pending[turn] - 1)

    def busy(self, turn=None):
        with self.lock:
            return self.pending[current(self.epoch) if turn is None else turn] > 0

    def heard(self, turn):
        with self.lock:
            text = " ".join(self.delivered.get(turn, []))
            if turn in self.partial:
                text += " [Interrupted during the next spoken phrase; the remainder was not delivered.]"
            return text.strip()

    CACHE_MAX_CHARS = 64
    memory = None        # set per instance in __init__; None disables caching
    warm_list = ()

    def warm(self, phrases):
        """Pre-synthesize phrases while idle so their first use is instant (persisted on disk)."""
        self.warm_list = list(self.warm_list) + [p for p in phrases if p and len(p) <= self.CACHE_MAX_CHARS]

    def _cache_path(self, text):
        return cache_path(self.voice_key, text, self.cache_dir)

    def _cached(self, text):
        if self.memory is None or len(text) > self.CACHE_MAX_CHARS:
            return None
        if text in self.memory:
            self.memory.move_to_end(text)
            return self.memory[text]
        path = self._cache_path(text)
        if path.is_file():
            try:
                samples = np.load(path)
                self._remember(text, samples, persist=False)
                return samples
            except (OSError, ValueError):
                return None
        return None

    def _remember(self, text, samples, persist=True):
        if self.memory is None:
            return
        self.memory[text] = samples
        while len(self.memory) > 48:
            self.memory.popitem(last=False)
        if persist:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                np.save(self._cache_path(text), samples)
            except OSError:
                pass

    def _warm_one(self):
        """Synthesizes one pending warm-up phrase; abandons it as soon as real speech is queued."""
        if self.synthesize is None or not self.synth_lock.acquire(blocking=False):
            return
        try:
            self._warm_locked()
        finally:
            self.synth_lock.release()

    def _warm_locked(self):
        text = self.warm_list.pop(0)
        if self._cached(text) is not None:
            return
        stop = threading.Event()
        chunks = []
        try:
            for samples in self.synthesize(text, stop=stop):
                if self.closed.is_set() or not self.text.empty():
                    stop.set()
                    self.warm_list.append(text)
                    return
                chunks.append(samples)
        except Exception:
            return
        if chunks:
            self._remember(text, np.concatenate(chunks))

    def _synth(self):
        while not self.closed.is_set():
            try:
                turn, text = self.text.get(timeout=0.1)
            except queue.Empty:
                if self.warm_list and not self.speaking:
                    self._warm_one()
                continue
            handed_off = False
            stop = threading.Event()
            try:
                check(self.epoch, turn)
                started = time.monotonic()
                if text.startswith(CHIME_PREFIX):
                    from .chimes import tone
                    self._put(self.audio, (turn, text, tone(text[len(CHIME_PREFIX):], self.rate), False), turn)
                    self._put(self.audio, (turn, text, None, True), turn)
                    handed_off = True
                    continue
                cached = self._cached(text)
                if cached is not None:
                    for i in range(0, len(cached), self.rate // 2):
                        self._put(self.audio, (turn, text, cached[i:i + self.rate // 2], False), turn)
                    self._put(self.audio, (turn, text, None, True), turn)
                    handed_off = True
                    self.emit("metric", turn, {"tts_cached": True})
                    continue
                chunks = [] if len(text) <= self.CACHE_MAX_CHARS else None
                self._wait_for_model(turn)
                with getattr(self, "synth_lock", None) or threading.Lock():
                    for samples in self.synthesize(text, stop=stop):
                        if self.closed.is_set() or current(self.epoch) != turn:
                            stop.set()
                            raise Cancelled()
                        if chunks is not None:
                            chunks.append(samples)
                        self._put(self.audio, (turn, text, samples, False), turn)
                if chunks:
                    self._remember(text, np.concatenate(chunks), persist=False)
                self._put(self.audio, (turn, text, None, True), turn)
                handed_off = True
                self.emit("metric", turn, {"tts_synthesis_ms": round((time.monotonic()-started)*1000)})
            except Cancelled:
                stop.set()
            except Exception as exc:
                stop.set()
                self.emit("error", turn, f"Speech synthesis: {exc}")
            finally:
                stop.set()
                if not handed_off:
                    self._done(turn)

    def _play(self):
        import sounddevice as sd
        stream = None
        active = None          # turn currently playing (on the PC stream, the phone, or both)
        phone_used = False
        phone_clock = 0.0      # when the phone will have played everything sent (phone-only pacing)
        last_text = None

        def open_stream():
            nonlocal stream
            stream = sd.OutputStream(samplerate=self.rate, channels=1, dtype="float32",
                                     blocksize=self.block, latency="low", device=self.config.output_device)
            stream.start()

        def close_pc(abort):
            nonlocal stream
            if stream is not None:
                try:
                    stream.abort() if abort else stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
                stream = None

        def finish(abort=False):
            nonlocal active, phone_used, last_text
            close_pc(abort)
            if phone_used and active is not None:
                self._to_phone(("flush" if abort else "end", active))
            if self.speaking:
                turn_out = active if active is not None else current(self.epoch)
                self.speaking = False
                self.emit("speaking", turn_out, False)
                self.emit("volume", turn_out, 0.0)
            active, phone_used, last_text = None, False, None

        try:
            while not self.closed.is_set():
                try:
                    turn, text, samples, final = self.audio.get(timeout=0.1)
                except queue.Empty:
                    if active is not None:
                        finish(abort=False)
                    continue
                cue = text.startswith(CHIME_PREFIX)
                if final:
                    if current(self.epoch) == turn and not cue:
                        with self.lock:
                            self.delivered[turn].append(text)
                            self.partial.pop(turn, None)
                    self._done(turn)
                    if active is not None and self.audio.empty() and not self.busy(turn):
                        finish(abort=False)
                    continue
                try:
                    check(self.epoch, turn)
                    if active is not None and active != turn:
                        finish(abort=True)
                    sinks = self.sinks(turn)
                    if "pc" in sinks and stream is None:
                        open_stream()
                    elif "pc" not in sinks and stream is not None:
                        close_pc(abort=False)  # handed off to the phone mid-reply
                    if active is None:
                        active, phone_clock = turn, time.monotonic()
                        self.speaking = True
                        self.emit("speaking", turn, True)
                        self.emit("metric", turn, {"first_audio_at": time.monotonic()})
                    if not cue and text != last_text:
                        last_text = text
                        self.spoken_log.append((time.monotonic(), text))
                        with self.lock:
                            self.partial[turn] = text
                    phone = "phone" in sinks
                    if phone:
                        phone_used = True
                        pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes()
                        self._to_phone(("audio", turn, self.rate, pcm))
                    for i in range(0, len(samples), self.block):
                        check(self.epoch, turn)
                        if self.playback_paused is not None and self.playback_paused.is_set():
                            paused_at = time.monotonic()
                            if stream is not None:
                                stream.stop()
                            if phone:
                                self._to_phone(("pause", turn))
                            while self.playback_paused.is_set() and not self.closed.wait(0.02):
                                check(self.epoch, turn)
                            check(self.epoch, turn)
                            if stream is not None:
                                stream.start()
                            if phone:
                                self._to_phone(("resume", turn))
                                phone_clock += time.monotonic() - paused_at
                            self.emit("speaking", turn, True)
                        block = samples[i:i+self.block]
                        if stream is not None:
                            stream.write(block.reshape(-1, 1))
                        else:
                            # Phone only: pace like real playback so interruption and 'heard' stay truthful.
                            phone_clock = max(phone_clock, time.monotonic() - PHONE_LEAD) + len(block) / self.rate
                            delay = phone_clock - time.monotonic() - PHONE_LEAD
                            if delay > 0:
                                time.sleep(delay)
                        if i % (self.block * 3) == 0:
                            self.emit("volume", turn, float(np.sqrt(np.mean(block**2))) * 10000)
                except Cancelled:
                    finish(abort=True)
                except Exception as exc:
                    self.emit("error", turn, f"Audio output: {exc}")
                    finish(abort=True)
        finally:
            finish(abort=True)

    def close(self):
        self.closed.set()


class Recognizer:
    def __init__(self, config):
        self.wake_model_path = ROOT / config.wake_model
        self.command_model = None
        self.guardrails = getattr(config, "stt_preprocess", True)
        self.last = {}
        # Register PyTorch's bundled CUDA DLL directory without waiting for `import torch`.
        import importlib.util
        import os
        spec = importlib.util.find_spec("torch")
        dll_dir = Path(spec.submodule_search_locations[0]) / "lib" if spec and spec.submodule_search_locations else None
        self.dll_handle = os.add_dll_directory(str(dll_dir)) if (dll_dir and dll_dir.is_dir() and hasattr(os, "add_dll_directory")) else None
        if self.dll_handle:
            # CTranslate2 also loads cuBLAS by name through the native search path.
            os.environ["PATH"] = str(dll_dir) + os.pathsep + os.environ.get("PATH", "")
        from faster_whisper import WhisperModel
        options = dict(cpu_threads=config.cpu_threads, num_workers=1)
        try:
            self.model = WhisperModel(config.whisper_model, device=config.whisper_device,
                                      compute_type="int8_float16" if config.whisper_device == "cuda" else "int8", **options)
        except Exception:
            self.model = WhisperModel(config.whisper_model, device="cpu", compute_type="int8", **options)

    def _check_media_verb(self, pcm, text):
        """Cross-check only ambiguous short music phrases using an independent acoustic model."""
        import json
        import vosk
        words = " ".join(re.findall(r"[a-z]+", text.lower()))
        address = re.match(r"^(?:(?:hey|okay) )?(?:jarvis|epsilon) ", words)
        command = words[address.end():] if address else words
        if not re.fullmatch(r"(?:(?:identify|post|pose|pass|pause|play|stop) )?(?:the |this )?music", command):
            return text
        if not self.command_model:
            self.command_model = vosk.Model(str(self.wake_model_path))
        # Open vocabulary: a constrained play/pause grammar forces guesses on noise.
        rec = vosk.KaldiRecognizer(self.command_model, 16000)
        rec.SetWords(True)
        pieces = []
        if rec.AcceptWaveform(pcm):
            pieces.extend(json.loads(rec.Result()).get("result", []))
        pieces.extend(json.loads(rec.FinalResult()).get("result", []))
        verbs = [w["word"] for w in pieces if w["word"] in {"pause", "stop", "play", "identify"} and w.get("conf", 0) >= .85]
        first = command.split()[0]
        if len(verbs) == 1 and verbs[0] == first:
            return text
        if first in {"pause", "stop", "play"} and not verbs:
            return text
        return (address[0] if address else "") + "the music"

    def transcribe(self, pcm):
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if not audio.size or np.max(np.abs(audio)) < .002:
            return ""
        from .audio_dsp import WHISPER_PROMPT, is_hallucination, prepare_for_stt, strip_hallucinations, voiced_ratio
        guard = getattr(self, "guardrails", False)
        voiced = voiced_ratio(audio)
        # The supervisor already segments speech. A second VAD pass can trim
        # the quiet onset again, materially changing a short imperative.
        options = dict(language="en", beam_size=3, temperature=0.0, condition_on_previous_text=False, vad_filter=False)
        if guard:
            audio = prepare_for_stt(audio)  # 80 Hz high-pass + -16 dBFS active-speech level
            options.update(no_speech_threshold=0.45, log_prob_threshold=-0.75, compression_ratio_threshold=2.2,
                           initial_prompt=WHISPER_PROMPT)
            if len(audio) > 16000 * 2.5:  # silence hallucinations appear on clips > 2.5 s too
                options.update(word_timestamps=True, hallucination_silence_threshold=1.5)
        segments, _ = self.model.transcribe(audio, **options)
        kept, dropped = [], []
        for s in segments:
            if s.no_speech_prob >= 0.60 or s.avg_logprob <= -0.95:
                continue
            seg_text = s.text.strip()
            if guard:
                if (s.no_speech_prob > 0.45 and s.avg_logprob < -0.75) or s.compression_ratio > 2.2:
                    dropped.append(seg_text[:40])
                    continue
                if is_hallucination(seg_text, voiced, s.avg_logprob):
                    dropped.append(seg_text[:40])
                    continue
                seg_text, stripped_n = strip_hallucinations(seg_text)
                if stripped_n:
                    dropped.append("trailing_boilerplate")
                if not seg_text or is_hallucination(seg_text, voiced, s.avg_logprob):
                    continue
            kept.append(seg_text)
        self.last = {"voiced_ratio": round(voiced, 2), "hallucinations_dropped": len(dropped)}
        text = " ".join(kept).strip()
        if guard and text:
            text, extra = strip_hallucinations(text)
            if extra:
                self.last["hallucinations_dropped"] += extra
        return self._check_media_verb(pcm, text) if text and len(audio) <= 16000 * 5 else text
