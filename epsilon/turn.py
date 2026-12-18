"""Smart end-of-turn detection: has the user finished speaking, or just paused mid-thought?

pipecat smart-turn v3.2 (BSD-2-Clause, https://huggingface.co/pipecat-ai/smart-turn-v3) listens to the last
8 seconds of the utterance - intonation, not words - and returns the probability that the turn is complete.
The supervisor's Segmenter asks it at the first short pause (~350 ms): complete -> end the turn now; incomplete
-> keep listening up to ~1.5 s ("open Chrome and..."). Any failure falls back to the fixed silence timeout.

Features are Whisper log-mel spectrograms computed with NumPy (identical to transformers'
WhisperFeatureExtractor(chunk_length=8) with do_normalize=True), so the supervisor needs only onnxruntime:
no torch, no transformers. ~10 ms per call on a CPU core.
"""
import logging
from pathlib import Path
import numpy as np
from .core import ROOT

log = logging.getLogger("epsilon")
MODEL_PATH = ROOT / "models" / "smart-turn" / "smart-turn-v3.2-cpu.onnx"
MODEL_URL = "https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx"
RATE, SECONDS, N_FFT, HOP, MELS = 16000, 8, 400, 160, 80


def _hz_to_mel(freq):
    """Slaney mel scale (librosa/transformers default for Whisper)."""
    freq = np.asarray(freq, dtype=np.float64)
    mels = 3.0 * freq / 200.0
    log_region = freq >= 1000.0
    return np.where(log_region, 15.0 + np.log(np.maximum(freq, 1e-10) / 1000.0) * (27.0 / np.log(6.4)), mels)


def _mel_to_hz(mels):
    mels = np.asarray(mels, dtype=np.float64)
    freq = 200.0 * mels / 3.0
    log_region = mels >= 15.0
    return np.where(log_region, 1000.0 * np.exp(np.log(6.4) / 27.0 * (mels - 15.0)), freq)


def mel_filters(n_mels=MELS, n_fft=N_FFT, rate=RATE):
    """(n_fft//2+1, n_mels) triangular Slaney-normalized filters."""
    fft_freqs = np.linspace(0, rate / 2, n_fft // 2 + 1)
    edges = _mel_to_hz(np.linspace(_hz_to_mel(0.0), _hz_to_mel(rate / 2), n_mels + 2))
    widths = np.diff(edges)
    slopes = edges[None, :] - fft_freqs[:, None]
    down = -slopes[:, :-2] / widths[:-1]
    up = slopes[:, 2:] / widths[1:]
    filters = np.maximum(0.0, np.minimum(down, up))
    return filters * (2.0 / (edges[2:n_mels + 2] - edges[:n_mels]))[None, :]


_FILTERS = None
_WINDOW = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N_FFT) / N_FFT))  # periodic Hann


def prepare(samples, seconds=SECONDS):
    """Keep the last `seconds`; zero-pad at the START (the end of speech stays at the end); normalize."""
    samples = np.asarray(samples, dtype=np.float32)
    size = seconds * RATE
    samples = samples[-size:] if len(samples) > size else np.pad(samples, (size - len(samples), 0))
    return ((samples - samples.mean()) / np.sqrt(samples.var() + 1e-7)).astype(np.float32)


def log_mel(samples):
    """Whisper log-mel: (80, frames) with frames = len // 160."""
    global _FILTERS
    if _FILTERS is None:
        _FILTERS = mel_filters()
    padded = np.pad(np.asarray(samples, dtype=np.float64), N_FFT // 2, mode="reflect")
    count = 1 + (len(padded) - N_FFT) // HOP
    frames = np.lib.stride_tricks.as_strided(padded, shape=(count, N_FFT),
                                             strides=(padded.strides[0] * HOP, padded.strides[0]))
    power = np.abs(np.fft.rfft(frames * _WINDOW, axis=1)) ** 2          # (frames, 201)
    mel = np.log10(np.maximum(power @ _FILTERS, 1e-10)).T[:, :-1]        # (80, frames-1): Whisper drops the last
    mel = np.maximum(mel, mel.max() - 8.0)
    return ((mel + 4.0) / 4.0).astype(np.float32)


def features(pcm):
    """int16 PCM bytes (16 kHz mono) -> model input (1, 80, 800)."""
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    return log_mel(prepare(samples))[None, :, :]


class TurnDetector:
    """complete(pcm) -> True (finished), False (mid-thought) or None (no opinion: use the fixed timeout)."""
    fast_ms = 350
    slow_ms = 1500

    def __init__(self, path=MODEL_PATH, threshold=0.5, threads=2):  # ~30 ms per call with 2 threads, ~55 with 1
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        self.session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name
        self.threshold = threshold
        self.last = None

    def probability(self, pcm):
        value = float(np.asarray(self.session.run(None, {self.input: features(pcm)})[0]).reshape(-1)[0])
        if not 0.0 <= value <= 1.0:  # an export that returns raw logits
            value = float(1.0 / (1.0 + np.exp(-value)))
        self.last = value
        return value

    def complete(self, pcm):
        if len(pcm) < RATE // 2:  # under 0.25 s of audio says nothing about intonation
            return None
        try:
            return self.probability(pcm) > self.threshold
        except Exception as exc:
            log.warning("Turn detector failed; using the silence timeout: %s", exc)
            return None


def load(config):
    """The detector, or None when disabled/unavailable (the Segmenter then behaves exactly as before)."""
    if not getattr(config, "smart_turn_detection", False):
        return None
    if not Path(MODEL_PATH).is_file():
        log.warning("Smart turn detection is on but %s is missing; run setup_epsilon.py", MODEL_PATH)
        return None
    try:
        detector = TurnDetector()
        log.info("Smart turn detection ready")
        return detector
    except Exception:
        log.exception("Smart turn detection unavailable")
        return None
