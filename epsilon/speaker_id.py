"""Voice ID: is this the owner speaking, or a guest?

WeSpeaker ResNet34-LM (CC-BY-4.0, https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM) turns an
utterance into a 256-number voice print; the cosine similarity to the owner's enrolled print decides
owner / guest. Enrollment (`main.py --enroll-voice`) records a few phrases and saves their mean print to
models/voices/owner_embedding.npy (git-ignored; it never leaves the PC).

Features are Kaldi filterbanks computed with NumPy (80 bins, 25/10 ms Hamming frames, pre-emphasis 0.97,
DC removal, 512-point FFT, waveform scaled to 16-bit range, per-utterance mean normalization), matching
WeSpeaker's torchaudio.compliance.kaldi.fbank front end. CPU only; ~20-40 ms per utterance.
"""
import logging
from pathlib import Path
import time
import numpy as np
from .core import ROOT

log = logging.getLogger("epsilon")
MODEL_PATH = ROOT / "models" / "speaker-id" / "voxceleb_resnet34_LM.onnx"
MODEL_URL = "https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/main/voxceleb_resnet34_LM.onnx"
OWNER_PATH = ROOT / "models" / "voices" / "owner_embedding.npy"
RATE = 16000
MIN_SECONDS = 0.4   # shorter clips carry too little voice to judge
SHORT_CLIP_SECONDS = 1.8  # below this, borderline scores are 'unknown' rather than 'guest'
INHERIT_SECONDS = 60.0    # short unknown follow-ups inherit the last confident speaker within this window
ENROLL_PHRASES = (
    "Epsilon, what's on my calendar for tomorrow afternoon?",
    "Open the browser and search for the weather this weekend.",
    "Remind me to call the dentist at five o'clock.",
    "Turn the volume down a little and play something relaxing.",
    "The quick brown fox jumps over the lazy dog near the river bank.",
)


def _kaldi_mel(freq):
    return 1127.0 * np.log(1.0 + np.asarray(freq, dtype=np.float64) / 700.0)


def kaldi_mel_banks(bins=80, fft_size=512, rate=RATE, low=20.0, high=0.0):
    """(bins, fft_size//2 + 1) triangular filters in Kaldi's mel scale (Nyquist column zero)."""
    high = high if high > 0 else high + rate / 2
    low_mel, high_mel = _kaldi_mel(low), _kaldi_mel(high)
    delta = (high_mel - low_mel) / (bins + 1)
    index = np.arange(bins)[:, None]
    left, center, right = low_mel + index * delta, low_mel + (index + 1) * delta, low_mel + (index + 2) * delta
    mel = _kaldi_mel(rate / fft_size * np.arange(fft_size // 2))[None, :]
    weights = np.maximum(0.0, np.minimum((mel - left) / (center - left), (right - mel) / (right - center)))
    return np.pad(weights, ((0, 0), (0, 1)))


_BANKS = None
_HAMMING = 0.54 - 0.46 * np.cos(2 * np.pi * np.arange(400) / 399)  # symmetric, as Kaldi uses


def fbank(samples, bins=80):
    """samples: float waveform in [-1, 1] at 16 kHz -> (frames, bins) log mel energies (no normalization)."""
    global _BANKS
    if _BANKS is None:
        _BANKS = kaldi_mel_banks(bins)
    wave = np.asarray(samples, dtype=np.float64) * 32768.0
    if len(wave) < 400:
        return np.zeros((0, bins), dtype=np.float32)
    count = 1 + (len(wave) - 400) // 160                      # snip_edges=True
    frames = np.lib.stride_tricks.as_strided(wave, shape=(count, 400), strides=(wave.strides[0] * 160, wave.strides[0])).copy()
    frames -= frames.mean(axis=1, keepdims=True)              # remove DC offset
    previous = np.concatenate([frames[:, :1], frames[:, :-1]], axis=1)
    frames = (frames - 0.97 * previous) * _HAMMING            # pre-emphasis, then window
    power = np.abs(np.fft.rfft(frames, n=512, axis=1)) ** 2   # zero-padded to 512
    energies = power @ _BANKS.T
    return np.log(np.maximum(energies, np.finfo(np.float32).eps)).astype(np.float32)


def features(pcm):
    """int16 PCM bytes -> (1, frames, 80) mean-normalized filterbanks (WeSpeaker's CMN)."""
    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    feats = fbank(samples)
    return (feats - feats.mean(axis=0, keepdims=True))[None, :, :]


def cosine(a, b):
    a, b = np.asarray(a, dtype=np.float64).ravel(), np.asarray(b, dtype=np.float64).ravel()
    return float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))


class SpeakerID:
    def __init__(self, path=MODEL_PATH, owner_path=OWNER_PATH, threshold=0.65, threads=2):
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.log_severity_level = 3
        self.session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        self.input = self.session.get_inputs()[0].name
        self.owner_path = Path(owner_path)
        self.threshold = threshold
        self.owner = np.load(self.owner_path) if self.owner_path.is_file() else None

    def embed(self, pcm):
        if len(pcm) < MIN_SECONDS * RATE * 2:
            return None
        value = np.asarray(self.session.run(None, {self.input: features(pcm)})[0], dtype=np.float32).reshape(-1)
        return value / (np.linalg.norm(value) + 1e-12)

    def identify(self, pcm):
        """('owner' | 'guest' | 'unknown', cosine score or None). unknown: too short or nobody enrolled."""
        if self.owner is None:
            return "unknown", None
        trimmed = _trim(pcm)
        usable = trimmed if len(trimmed) >= MIN_SECONDS * RATE * 2 else pcm
        embedding = self.embed(usable)
        if embedding is None:
            return "unknown", None
        score = cosine(embedding, self.owner)
        if score >= self.threshold:
            return "owner", round(score, 3)
        speech_sec = len(usable) / (RATE * 2)
        if speech_sec < SHORT_CLIP_SECONDS and score >= self.threshold - 0.25:
            return "unknown", round(score, 3)
        return "guest", round(score, 3)

    def enroll(self, clips):
        prints = [e for e in (self.embed(c) for c in clips) if e is not None]
        if len(prints) < 2:
            raise ValueError("I need at least two clear recordings to learn your voice.")
        owner = np.mean(prints, axis=0)
        owner /= np.linalg.norm(owner)
        self.owner_path.parent.mkdir(parents=True, exist_ok=True)
        np.save(self.owner_path, owner.astype(np.float32))
        self.owner = owner
        return [round(cosine(p, owner), 3) for p in prints]


WEAK_SECONDS = 2.0    # a "guest" verdict on a clip shorter than this is weak evidence
WEAK_VOICED = 0.5     # ... or on a clip that is mostly not voice (noise, music, a cough)
NEAR_MISS = 0.06      # ... or a score this close under the threshold (Dec 7: long owner clips at 0.532 vs 0.58)


def weak_guest(score=None, seconds=None, voiced_ratio=None, threshold=None):
    """A guest verdict that shouldn't override a recently verified owner."""
    return bool((seconds is not None and seconds < WEAK_SECONDS)
                or (voiced_ratio is not None and voiced_ratio < WEAK_VOICED)
                or (score is not None and threshold is not None and score >= threshold - NEAR_MISS))


class SpeakerTracker:
    """Remember the last confident speaker briefly so 1-2 s follow-ups don't drop owner context."""
    def __init__(self, window=INHERIT_SECONDS, threshold=None):
        self.window = window
        self.threshold = threshold
        self.last_speaker = None
        self.last_at = 0.0

    def resolve(self, speaker, now=None, score=None, seconds=None, voiced_ratio=None):
        """Returns worker source: 'mic' (fresh owner), 'mic_inherited', 'mic_unverified', or 'guest'.

        A weak guest verdict (short or noisy clip, or a near miss) is treated like 'unknown': it inherits a recent
        owner and never overwrites last_speaker, so one noisy 1.2 s clip can't lock the owner out for a minute."""
        now = time.monotonic() if now is None else now
        if speaker == "owner":
            self.last_speaker, self.last_at = "owner", now
            return "mic"
        weak = speaker == "guest" and weak_guest(score, seconds, voiced_ratio, self.threshold)
        if speaker == "guest" and not weak:
            self.last_speaker, self.last_at = "guest", now
            return "guest"
        # 'unknown' (short / borderline clip): inherit recent confident speaker, never for confirmations.
        if self.last_speaker == "owner" and now - self.last_at <= self.window:
            return "mic_inherited"
        if self.last_speaker == "guest" and now - self.last_at <= self.window:
            return "guest"
        return "guest" if speaker == "guest" else "mic_unverified"


def load(config):
    """SpeakerID when voice_id_enabled and the model exists, else None (everyone is treated as the owner)."""
    if not getattr(config, "voice_id_enabled", False):
        return None
    if not MODEL_PATH.is_file():
        log.warning("Voice ID is on but %s is missing; run setup_epsilon.py", MODEL_PATH)
        return None
    try:
        model = SpeakerID(threshold=config.voice_id_threshold)
        if model.owner is None:
            log.warning("Voice ID is on but no voice is enrolled; run main.py --enroll-voice")
        return model
    except Exception:
        log.exception("Voice ID unavailable")
        return None


# ---------------------------------------------------------------------------- command line (main.py)
def _record(seconds, device):
    import sounddevice as sd
    audio = sd.rec(int(seconds * RATE), samplerate=RATE, channels=1, dtype="int16", device=device)
    sd.wait()
    return audio.reshape(-1).tobytes()


def _trim(pcm):
    """Drop leading/trailing quiet so the print is made of voice, not room noise."""
    samples = np.frombuffer(pcm, dtype=np.int16)
    frames = samples[: len(samples) // 480 * 480].reshape(-1, 480).astype(np.float32) / 32768.0
    loud = np.flatnonzero(np.sqrt((frames ** 2).mean(axis=1)) > 0.01)
    if not len(loud):
        return b""
    return samples[loud[0] * 480:(loud[-1] + 1) * 480].tobytes()


def enroll_cli(config):
    if not MODEL_PATH.is_file():
        print(f"Voice ID model missing: run setup_epsilon.py first ({MODEL_PATH.name}).")
        return 1
    model = SpeakerID(threshold=config.voice_id_threshold)
    print("Voice enrollment: read each sentence aloud in your normal voice, about where you usually sit.")
    clips = []
    for number, phrase in enumerate(ENROLL_PHRASES, 1):
        input(f"\n{number}/{len(ENROLL_PHRASES)} Press Enter, then say:\n    \"{phrase}\"")
        print("    Recording for 5 seconds...")
        clip = _trim(_record(5.0, config.input_device))
        if len(clip) < RATE * 2:  # under a second of voice
            print("    I barely heard anything; that one is skipped.")
            continue
        clips.append(clip)
    scores = model.enroll(clips)
    print(f"\nSaved your voice print to {OWNER_PATH}.")
    print(f"Each recording vs. the print: {scores} (higher is more consistent; threshold {model.threshold}).")
    print('Set "voice_id_enabled": true in epsilon.json to use it. Check it with: main.py --verify-voice')
    return 0


def verify_cli(config):
    if not MODEL_PATH.is_file() or not OWNER_PATH.is_file():
        print("Run setup_epsilon.py and main.py --enroll-voice first.")
        return 1
    model = SpeakerID(threshold=config.voice_id_threshold)
    for attempt in range(3):
        input(f"\n{attempt + 1}/3 Press Enter and say anything for 4 seconds (try someone else's voice too)...")
        speaker, score = model.identify(_trim(_record(4.0, config.input_device)))
        print(f"    {speaker} (similarity {score}, threshold {model.threshold})")
    print("\nTune voice_id_threshold in epsilon.json: raise it if guests pass as you, lower it if you get rejected.")
    return 0
