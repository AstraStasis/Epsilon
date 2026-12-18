"""Subtle synthesized HUD cues: pure NumPy sine tones with a soft envelope, no audio assets.

Used by the supervisor (double-clap wake, hidden-orb confirmation) and the awake worker (finished background
task, watcher alerts). Each cue is under ~150 ms and quiet, so it informs without competing with speech.
"""
import numpy as np

# (frequency Hz, duration s) per note; a small gap separates notes.
CUES = {
    "wake": ((659.3, 0.045), (987.8, 0.07)),      # rising fifth: "I'm up"
    "shown": ((587.3, 0.04), (880.0, 0.06)),
    "hidden": ((880.0, 0.04), (587.3, 0.06)),     # falling: "out of the way, still listening"
    "done": ((523.3, 0.045), (659.3, 0.045), (784.0, 0.07)),  # bright arpeggio: task finished
    "alert": ((880.0, 0.05), (880.0, 0.05)),      # double tap: watcher / watchdog
    "phone": ((740.0, 0.04), (1108.7, 0.05)),     # handoff to/from the phone
}


def tone(kind, rate=24000, volume=0.12):
    """float32 mono samples for a cue (empty for an unknown kind)."""
    notes = CUES.get(kind)
    if not notes:
        return np.zeros(0, dtype=np.float32)
    gap = np.zeros(int(rate * 0.012), dtype=np.float32)
    parts = []
    for frequency, seconds in notes:
        t = np.arange(int(rate * seconds), dtype=np.float32) / rate
        attack = np.minimum(1.0, t / 0.004)
        decay = np.exp(-t / (seconds * 0.45))
        wave = np.sin(2 * np.pi * frequency * t) + 0.18 * np.sin(4 * np.pi * frequency * t)  # glassy 2nd harmonic
        parts.extend([(wave * attack * decay).astype(np.float32), gap])
    samples = np.concatenate(parts[:-1])
    peak = float(np.max(np.abs(samples))) or 1.0
    return (samples / peak * volume).astype(np.float32)


def play(kind, device=None, volume=0.12):
    """Fire-and-forget local playback (supervisor side). Failures are silent: a cue is never essential."""
    try:
        import sounddevice as sd
        samples = tone(kind, 24000, volume)
        if samples.size:
            sd.play(samples, 24000, device=device, blocking=False)
    except Exception:
        pass
