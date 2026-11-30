"""Double-clap detection on 30 ms, 16 kHz int16 frames. NumPy only; cheap enough for standby.

A clap is a sharp, broadband transient that decays within ~100 ms. Speech has slower
attacks, lower-frequency energy and keeps going, so it fails the attack, brightness or
decay checks. Two confirmed claps 0.15-0.9 s apart trigger once, then the detector rests.
"""
from collections import deque
import numpy as np

FRAME_SECONDS = 0.03


class ClapDetector:
    def __init__(self, min_peak=0.08, floor_ratio=6.0, brightness=0.35,
                 min_gap=0.15, max_gap=0.9, cooldown=1.5):
        self.min_peak, self.floor_ratio, self.brightness = min_peak, floor_ratio, brightness
        self.min_gap, self.max_gap, self.cooldown = min_gap, max_gap, cooldown
        self.reset()

    def reset(self):
        self.clock = 0.0
        self.floor = 0.002
        self.history = deque(maxlen=3)      # RMS of the frames before the current one
        self.pending = None                 # (time, rms) of a transient awaiting decay check
        self.after = []
        self.claps = deque(maxlen=4)
        self.rest_until = 0.0
        self.last = {}

    def feed(self, frame):
        """Returns True exactly once per detected double clap."""
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
        self.clock += len(samples) / 16000.0
        if not len(samples):
            return False
        rms = float(np.sqrt(np.mean(samples * samples)) + 1e-9)
        detected = False

        if self.pending is not None:
            self.after.append(rms)
            if len(self.after) >= 3:
                when, peak_rms = self.pending
                # Frames 60-90 ms later must have dropped well below the transient.
                if max(self.after[1:3]) < 0.3 * peak_rms:
                    detected = self._confirm(when)
                self.pending, self.after = None, []
        elif self.clock >= self.rest_until:
            peak = float(np.max(np.abs(samples)))
            prior = min(self.history) if self.history else rms
            diff = np.diff(samples)
            bright = float(np.mean(diff * diff) / (np.mean(samples * samples) + 1e-12))
            self.last = {"peak": round(peak, 3), "rms": round(rms, 4), "floor": round(self.floor, 4),
                         "brightness": round(bright, 2)}
            if (peak >= self.min_peak and rms >= self.floor * self.floor_ratio and
                    rms >= prior * 4 and bright >= self.brightness):
                self.pending, self.after = (self.clock, rms), []

        if self.pending is None and rms < self.floor * 3:
            # Track the background level slowly, ignoring loud events.
            self.floor = 0.98 * self.floor + 0.02 * max(rms, 1e-4)
        self.history.append(rms)
        return detected

    def _confirm(self, when):
        self.claps.append(when)
        if len(self.claps) >= 2:
            gap = self.claps[-1] - self.claps[-2]
            if self.min_gap <= gap <= self.max_gap:
                self.claps.clear()
                self.rest_until = self.clock + self.cooldown
                return True
        # Drop claps too old to pair with a future one.
        while self.claps and when - self.claps[0] > self.max_gap:
            self.claps.popleft()
        return False
