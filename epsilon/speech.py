"""Awake-only recognition and cancellable, bounded TTS playback (Kokoro, Piper, or Pocket-TTS)."""
from collections import defaultdict, OrderedDict
import hashlib
from pathlib import Path
import queue
import threading
import time
import re
import numpy as np
from .core import ROOT, Cancelled, check, current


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


class Speech:
    def __init__(self, config, epoch, emit, playback_paused=None):
        self.config, self.epoch, self.emit = config, epoch, emit
        self.playback_paused = playback_paused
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
        voice_id = {"piper": config.piper_model,
                    "pocket": f"{config.pocket_voice}|{config.pocket_temp}|{config.pocket_quantize}"}.get(
            config.tts_backend, config.voice)
        self.voice_key = f"{config.tts_backend}|{voice_id}|{config.voice_speed}|{self.rate}"
        if config.tts_backend in {"piper", "pocket"}:
            ref = ROOT / (config.pocket_voice if config.tts_backend == "pocket" else config.piper_model)
            if ref.is_file():
                stat = ref.stat()
                self.voice_key += f"|{stat.st_size}|{stat.st_mtime_ns}"
        self.cache_dir = ROOT / "models" / "voices" / "cache"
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
        digest = hashlib.sha1(f"{self.voice_key}|{text}".encode("utf-8")).hexdigest()[:20]
        return self.cache_dir / f"{digest}.npy"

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
        stream_turn = None

        def close_stream(abort=False):
            nonlocal stream, stream_turn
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
            if self.speaking:
                turn_out = stream_turn if stream_turn is not None else current(self.epoch)
                self.speaking = False
                self.emit("speaking", turn_out, False)
                self.emit("volume", turn_out, 0.0)
            stream_turn = None

        try:
            while not self.closed.is_set():
                try:
                    turn, text, samples, final = self.audio.get(timeout=0.1)
                except queue.Empty:
                    if stream is not None:
                        close_stream(abort=False)
                    continue
                if final:
                    if current(self.epoch) == turn:
                        with self.lock:
                            self.delivered[turn].append(text)
                            self.partial.pop(turn, None)
                    self._done(turn)
                    if stream is not None and self.audio.empty() and not self.busy(turn):
                        close_stream(abort=False)
                    continue
                try:
                    check(self.epoch, turn)
                    if stream is not None and stream_turn != turn:
                        close_stream(abort=True)
                    if stream is None:
                        stream = sd.OutputStream(samplerate=self.rate, channels=1, dtype="float32",
                                                 blocksize=self.block, latency="low", device=self.config.output_device)
                        stream.start()
                        stream_turn = turn
                        self.speaking = True
                        self.emit("speaking", turn, True)
                        self.emit("metric", turn, {"first_audio_at": time.monotonic()})
                    with self.lock:
                        self.partial[turn] = text
                    for i in range(0, len(samples), self.block):
                        check(self.epoch, turn)
                        if self.playback_paused is not None and self.playback_paused.is_set():
                            stream.stop()
                            while self.playback_paused.is_set() and not self.closed.wait(0.02):
                                check(self.epoch, turn)
                            check(self.epoch, turn)
                            stream.start()
                            self.emit("speaking", turn, True)
                        block = samples[i:i+self.block]
                        stream.write(block.reshape(-1, 1))
                        if i % (self.block * 3) == 0:
                            self.emit("volume", turn, float(np.sqrt(np.mean(block**2))) * 10000)
                except Cancelled:
                    close_stream(abort=True)
                except Exception as exc:
                    self.emit("error", turn, f"Audio output: {exc}")
                    close_stream(abort=True)
        finally:
            close_stream(abort=True)

    def close(self):
        self.closed.set()


class Recognizer:
    def __init__(self, config):
        self.wake_model_path = ROOT / config.wake_model
        self.command_model = None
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
        # The supervisor already segments speech. A second VAD pass can trim
        # the quiet onset again, materially changing a short imperative.
        segments, _ = self.model.transcribe(audio, language="en", beam_size=3, temperature=0.0,
                                            condition_on_previous_text=False, vad_filter=False)
        text = " ".join(s.text.strip() for s in segments
                        if s.no_speech_prob < 0.60 and s.avg_logprob > -0.95).strip()
        return self._check_media_verb(pcm, text) if text and len(audio) <= 16000 * 5 else text
