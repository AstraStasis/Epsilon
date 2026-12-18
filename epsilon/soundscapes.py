"""Phase 18: Offline Procedural Focus Soundscapes (Zero VRAM, Zero Internet).

Generates soothing continuous background ambience (`rain`, `brown`, `fireplace`, `cafe`) on CPU
using NumPy DSP and plays it cleanly through `sounddevice`, with built-in volume + auto-duck
multipliers so Epsilon's voice always stays crisp over top.
"""
import logging
import threading
import numpy as np

log = logging.getLogger("epsilon")

SOUNDSCAPES = ("rain", "brown", "fireplace", "cafe")
ALIASES = {
    "rain": "rain", "light rain": "rain", "storm": "rain",
    "brown": "brown", "brown noise": "brown", "focus": "brown", "white noise": "brown",
    "fireplace": "fireplace", "fire": "fireplace", "crackling": "fireplace",
    "cafe": "cafe", "coffee shop": "cafe", "lofi": "cafe",
}


def normalize_kind(kind):
    key = str(kind or "").strip().lower()
    return ALIASES.get(key, key if key in SOUNDSCAPES else "")


def generate_chunk(kind, frames, sr=24000, rng=None, state=None):
    """Generates one float32 mono audio buffer in [-1, 1] for `kind`."""
    rng = rng if rng is not None else np.random.default_rng()
    state = state if state is not None else {}
    n = max(64, int(frames))
    white = rng.standard_normal(n).astype(np.float32)

    # Leaky integrator for warm low-passed brown noise
    def _brown(noise, alpha=0.04, key="b"):
        prev = float(state.get(key, 0.0))
        out = np.empty(n, dtype=np.float32)
        decay = 1.0 - alpha
        for i in range(n):
            prev = prev * decay + float(noise[i]) * alpha
            out[i] = prev
        state[key] = prev
        return out

    mode = normalize_kind(kind) or "brown"
    if mode == "brown":
        sig = _brown(white, alpha=0.035) * 3.8
    elif mode == "rain":
        # Smooth rain bed + fine droplet patter
        bed = _brown(white, alpha=0.14) * 1.4
        drops = (rng.random(n) > 0.996).astype(np.float32) * rng.uniform(-0.35, 0.35, n).astype(np.float32)
        sig = bed + drops
    elif mode == "fireplace":
        # Deep rumble + sparse crisp wood crackles
        rumble = _brown(white, alpha=0.025) * 4.2
        crackles = (rng.random(n) > 0.9985).astype(np.float32) * rng.uniform(-0.75, 0.75, n).astype(np.float32)
        sig = rumble + crackles
    else:  # cafe
        # Warm low murmur with gentle slow amplitude modulation
        phase = float(state.get("phase", 0.0))
        t = (np.arange(n, dtype=np.float32) / float(sr)) + phase
        state["phase"] = float(t[-1] + 1.0 / sr)
        murmur = _brown(white, alpha=0.06) * 2.5 * (0.75 + 0.25 * np.sin(2.0 * np.pi * 0.22 * t))
        clink = (rng.random(n) > 0.9994).astype(np.float32) * 0.2 * np.sin(2.0 * np.pi * 1800.0 * t)
        sig = murmur + clink
    return np.clip(sig, -0.95, 0.95).astype(np.float32)


class SoundscapePlayer:
    """Non-blocking background audio stream for offline focus soundscapes."""

    def __init__(self, sample_rate=24000, volume=0.25, *, stream_factory=None):
        self.sample_rate = int(sample_rate)
        self.volume = max(0.0, min(1.0, float(volume)))
        self._duck_gain = 1.0
        self._kind = ""
        self._stream = None
        self._stream_factory = stream_factory
        self._lock = threading.Lock()
        self._rng = np.random.default_rng()
        self._state = {}

    @property
    def active(self):
        with self._lock:
            return bool(self._kind and self._stream is not None)

    @property
    def current(self):
        with self._lock:
            return self._kind

    def _callback(self, outdata, frames, time_info, status):
        with self._lock:
            kind = self._kind
            gain = self.volume * self._duck_gain
        if not kind:
            outdata.fill(0)
            return
        chunk = generate_chunk(kind, frames, sr=self.sample_rate, rng=self._rng, state=self._state)
        outdata[:, 0] = chunk * gain

    def play(self, kind="rain", volume=None):
        mode = normalize_kind(kind)
        if not mode:
            return False, f"Choose one of: {', '.join(SOUNDSCAPES)}."
        if volume is not None:
            self.volume = max(0.0, min(1.0, float(volume)))
        with self._lock:
            self._kind = mode
            self._state.clear()
            if self._stream is not None:
                return True, f"Switched background soundscape to {mode}."
        try:
            if callable(self._stream_factory):
                stream = self._stream_factory(self.sample_rate, self._callback)
            else:
                import sounddevice as sd
                stream = sd.OutputStream(
                    samplerate=self.sample_rate, channels=1, dtype="float32",
                    blocksize=1024, callback=self._callback,
                )
            stream.start()
        except Exception as exc:
            with self._lock:
                self._kind = ""
            return False, f"Couldn't start {mode} soundscape: {exc}"
        with self._lock:
            self._stream = stream
        return True, f"Playing {mode} soundscape."

    def stop(self):
        with self._lock:
            stream, self._stream = self._stream, None
            was = self._kind
            self._kind = ""
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        return True, (f"Stopped {was} soundscape." if was else "No soundscape is playing.")

    def set_volume(self, volume):
        self.volume = max(0.0, min(1.0, float(volume)))
        return True, f"Soundscape volume set to {round(self.volume * 100)} percent."

    def duck(self, factor=0.2):
        with self._lock:
            self._duck_gain = max(0.0, min(1.0, float(factor)))

    def restore(self):
        with self._lock:
            self._duck_gain = 1.0
