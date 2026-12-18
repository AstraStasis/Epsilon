"""Front-end audio processing for far-field use. NumPy only, so the supervisor can use it in standby.

- EchoCanceller: partitioned-block frequency-domain NLMS (overlap-save). The reference is what the PC itself
  plays (WASAPI loopback), so Epsilon's voice, music and call audio are subtracted from the microphone
  before voice detection. Adaptation freezes during double talk so the user's own voice is not cancelled.
- ReferenceBuffer: keeps the loopback reference as fresh as possible, which keeps the echo path causal.
- NoiseFloor: rolling 5-second floor of non-speech frames; speech must rise clearly above it.
- prepare_for_stt: 80 Hz high-pass and -16 dBFS active-speech normalization before Whisper.
- Recognition guardrails: classic Whisper silence hallucinations and Epsilon hearing itself.
"""
from collections import deque
import re
import threading
import numpy as np

RATE = 16000
FRAME = 480  # 30 ms


# ---------------------------------------------------------------------------- echo cancellation
class ReferenceBuffer:
    """FIFO of reference (loopback) samples, consumed one microphone frame at a time.

    The backlog is trimmed so the reference block handed to the canceller is the most recent one: the
    microphone hears playback 30-200 ms after it is rendered, so a fresh reference keeps that delay inside
    the filter's tail. Underruns are zero-filled (nothing playing)."""

    def __init__(self, max_backlog=2 * FRAME):
        self.data = np.zeros(0, dtype=np.float32)
        self.max_backlog = max_backlog
        self.lock = threading.Lock()

    def write(self, samples):
        samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        with self.lock:
            self.data = np.concatenate((self.data, samples))[-RATE:]

    def consume(self, count=FRAME):
        with self.lock:
            if len(self.data) > self.max_backlog + count:
                self.data = self.data[-(self.max_backlog + count):]
            block, self.data = self.data[:count], self.data[count:]
        if len(block) < count:
            block = np.concatenate((block, np.zeros(count - len(block), dtype=np.float32)))
        return block


class EchoCanceller:
    """PBFDAF NLMS with a gradient constraint. process(mic_int16_bytes, reference_float) -> int16 bytes."""

    def __init__(self, block=FRAME, partitions=10, mu=0.5, leak=0.9999):
        self.n, self.p, self.mu, self.leak = block, partitions, mu, leak
        self.k = block + 1  # rfft bins of a 2N transform
        self.weights = np.zeros((partitions, self.k), dtype=np.complex128)
        self.history = np.zeros((partitions, self.k), dtype=np.complex128)
        self.previous = np.zeros(block, dtype=np.float64)
        self.power = np.full(self.k, 1e-6)
        self.erle = 0.0  # smoothed echo-return-loss enhancement estimate, dB

    def reset(self):
        self.weights[:] = 0
        self.history[:] = 0
        self.previous[:] = 0
        self.power[:] = 1e-6
        self.erle = 0.0

    def process_float(self, mic, reference):
        n = self.n
        mic = np.asarray(mic, dtype=np.float64)
        reference = np.asarray(reference, dtype=np.float64)
        spectrum = np.fft.rfft(np.concatenate((self.previous, reference)))
        self.previous = reference
        self.history = np.roll(self.history, 1, axis=0)
        self.history[0] = spectrum
        ref_energy = float(np.dot(reference, reference)) / n
        if ref_energy < 1e-9 and not self.weights.any():
            return mic  # nothing playing and nothing learned: pass through
        echo = np.fft.irfft((self.weights * self.history).sum(axis=0), 2 * n)[n:]
        error = mic - echo
        mic_energy = float(np.dot(mic, mic)) / n + 1e-12
        err_energy = float(np.dot(error, error)) / n + 1e-12
        if ref_energy > 1e-7:
            gain = 10 * np.log10(mic_energy / err_energy)
            self.erle = 0.95 * self.erle + 0.05 * gain
            # Double talk: once converged, an error louder than the mic means a near-end voice. Freeze.
            double_talk = self.erle > 6 and err_energy > 0.5 * mic_energy
            if not double_talk:
                self.power = 0.9 * self.power + 0.1 * np.abs(spectrum) ** 2
                err_spectrum = np.fft.rfft(np.concatenate((np.zeros(n), error)))
                gradient = self.mu * np.conj(self.history) * err_spectrum / (self.power * self.p + 1e-8)
                constrained = np.fft.irfft(gradient, 2 * n, axis=1)
                constrained[:, n:] = 0
                self.weights = self.leak * self.weights + np.fft.rfft(constrained, axis=1)
        return error

    def process(self, frame, reference):
        mic = np.frombuffer(frame, dtype=np.int16).astype(np.float64) / 32768.0
        if len(mic) != self.n:
            return frame
        out = self.process_float(mic, reference)
        if out is mic:
            return frame  # passed through untouched
        return np.clip(np.rint(out * 32768.0), -32768, 32767).astype(np.int16).tobytes()


def downmix_48k_to_16k(mono48):
    """Block-average decimation (as used for call loopback); good enough for an echo reference."""
    usable = len(mono48) - len(mono48) % 3
    return np.asarray(mono48[:usable], dtype=np.float32).reshape(-1, 3).mean(axis=1)


# ---------------------------------------------------------------------------- level tracking
class NoiseFloor:
    """Median RMS of recent non-speech frames over ~5 s; a speech frame must clearly exceed it."""

    def __init__(self, seconds=5.0, ratio=1.8):
        self.values = deque(maxlen=int(seconds * 1000 / 30))
        self.ratio = ratio
        self._floor = 0.0
        self._dirty = False

    def add(self, rms):
        self.values.append(float(rms))
        self._dirty = True

    @property
    def floor(self):
        if self._dirty and self.values:
            self._floor = float(np.median(self.values))
            self._dirty = False
        return self._floor

    def gate(self, minimum):
        return max(minimum, self.floor * self.ratio)


def frame_rms(samples, size=FRAME):
    usable = len(samples) - len(samples) % size
    if not usable:
        return np.zeros(0)
    blocks = np.asarray(samples[:usable], dtype=np.float64).reshape(-1, size)
    return np.sqrt(np.mean(blocks * blocks, axis=1))


def voiced_ratio(samples, size=FRAME):
    """Fraction of 30 ms frames clearly above the clip's own quiet level (a crude, model-free voicing cue)."""
    levels = frame_rms(samples, size)
    if not len(levels):
        return 0.0
    quiet = max(float(np.percentile(levels, 20)), 1e-4)
    return float(np.mean(levels > max(quiet * 3, 0.004)))


# ---------------------------------------------------------------------------- pre-Whisper cleanup
def highpass(samples, cutoff=80.0, rate=RATE):
    """Zero-phase FFT high-pass with a short raised-cosine transition (removes rumble, desk thumps, mains hum)."""
    samples = np.asarray(samples, dtype=np.float32)
    if samples.size < 64:
        return samples
    spectrum = np.fft.rfft(samples)
    freqs = np.fft.rfftfreq(samples.size, 1 / rate)
    low = cutoff * 0.5
    response = np.clip((freqs - low) / (cutoff - low), 0, 1)
    response = 0.5 - 0.5 * np.cos(np.pi * response)
    return np.fft.irfft(spectrum * response, samples.size).astype(np.float32)


def normalize_level(samples, target_dbfs=-16.0, max_gain_db=20.0, min_gain_db=-10.0):
    """Scales active speech to target_dbfs (RMS of the louder frames), never clipping peaks."""
    samples = np.asarray(samples, dtype=np.float32)
    levels = frame_rms(samples)
    if not len(levels) or float(levels.max()) < 1e-4:
        return samples
    active = levels[levels >= max(float(np.percentile(levels, 50)), 1e-4)]
    level = float(np.sqrt(np.mean(active ** 2)))
    gain_db = np.clip(target_dbfs - 20 * np.log10(level + 1e-9), min_gain_db, max_gain_db)
    gain = 10 ** (gain_db / 20)
    peak = float(np.max(np.abs(samples))) * gain
    if peak > 0.97:
        gain *= 0.97 / peak
    return (samples * gain).astype(np.float32)


def prepare_for_stt(samples):
    return normalize_level(highpass(samples))


# ---------------------------------------------------------------------------- recognition guardrails
WHISPER_PROMPT = "Jarvis, Epsilon, Windows desktop commands, group mode."
# Unmistakable YouTube / captioning hallucinations: drop even at high voiced_ratio or when trailing a real command.
BOILERPLATE_RE = re.compile(
    r"(?:(?:thank(?:s| you)(?: (?:so|very) much)? for (?:watching|listening|viewing)"
    r"(?:,? and (?:don'?t forget to )?(?:like and )?subscribe(?: to (?:my|the|our) channel)?(?: for more videos?(?: like this(?: one)?)?)?)?)"
    r"|(?:(?:please )?(?:don'?t forget to )?(?:like,? share,? and |like and )?subscribe(?: to (?:my|the|our) channel)?(?: for more videos?(?: like this(?: one)?)?)?)"
    r"|(?:see you(?: all)?(?: in the)? next (?:video|episode))"
    r"|(?:(?:subtitles?|transcribed|captioned) by (?:[^\s.!?]+(?:\.\w+)?\s*)+|amara\.org[^!?]*|www\.mooji\.org[^!?]*))"
    r"[.!?]*", re.I)
HALLUCINATIONS = re.compile(
    r"^(?:thank(?:s| you)(?: (?:so|very) much)?(?: for (?:watching|listening|your (?:attention|time)))?|"
    r"(?:please )?(?:don'?t forget to )?(?:like and )?subscribe(?: to (?:my|the|our) channel)?(?: for more videos?(?: like this(?: one)?)?)?|"
    r"see you(?: in the)? next (?:time|video)|"
    r"bye(?: bye)?|you|okay|so|hmm|subtitles? by .*|transcribed by .*|amara\.org.*|"
    r"(?:♪|music|applause|laughter|silence)(?: \w+)?)[.!?]*$", re.I)


def _plain(text):
    return " ".join(re.sub(r"[^\w\s'.♪]", " ", str(text or "").lower()).split())


def strip_hallucinations(text):
    """Strip unmistakable YouTube/subtitle outro hallucinations while keeping the real spoken command."""
    original = str(text or "").strip()
    if not original:
        return "", 0
    cleaned, count = BOILERPLATE_RE.subn("", original)
    if count:
        cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;-")
    return cleaned, count


def is_hallucination(text, voiced=1.0, logprob=0.0):
    """Drops Whisper's stock outputs for silence/noise when the audio barely contained voice or the model
    was unsure, unmistakable YouTube/caption boilerplate at any level, and any echo of the decoding prompt."""
    said = _plain(text).strip(" .!?")
    if not said:
        return True
    prompt = _plain(WHISPER_PROMPT).strip(" .")
    if said == prompt or (len(said) > 12 and said in prompt):
        return True
    stripped, count = strip_hallucinations(text)
    if count and not stripped.strip(" .!?"):
        return True
    if HALLUCINATIONS.match(said):
        return voiced < 0.3 or logprob < -0.6
    return False


def _tokens(text):
    return [w for w in re.findall(r"[a-z0-9']+", str(text or "").lower()) if w not in {"the", "a", "an"}]


def echo_overlap(text, reference):
    words = _tokens(text)
    if not words:
        return 0.0
    heard = set(_tokens(reference))
    return sum(w in heard for w in words) / len(words)


def self_echo_verdict(text, reference, *, echo_risk, require_name, names=("epsilon", "jarvis"), control=False,
                      verified_owner=False, duration_ms=0):
    """Decides whether speech captured during/just after Epsilon's own playback is the user ('accept') or
    Epsilon hearing itself ('echo', 'not_addressed').

    echo_risk: captured through open speakers without pausing playback. control: a stop/sleep phrase."""
    words = _tokens(text)
    names = {n.lower() for n in names}
    rest = [w for w in words if w not in names]
    if not words:
        return "empty"
    if echo_risk and require_name and len(rest) == len(words):
        return "not_addressed"
    # In headphones mode (echo_risk=False), playback was already paused at speech onset:
    # a verified owner voice or a multi-second utterance (>=2.2 s) cannot be bleed from paused audio.
    if not echo_risk and (verified_owner or (duration_ms and duration_ms >= 2200)):
        return "accept"
    overlap = echo_overlap(" ".join(rest), reference) if rest else 0.0
    threshold = 0.6 if echo_risk else 0.8
    if len(rest) >= 3 and overlap >= threshold:
        return "echo"
    if echo_risk and not require_name and len(rest) < 3 and overlap > 0 and not control:
        return "echo"
    return "accept"
