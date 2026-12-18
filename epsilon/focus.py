"""Phase 15: Focus / Pomodoro Coach with gentle distraction detection."""
import re
import threading
import time

DEFAULT_DISTRACTIONS = (
    "youtube", "reddit", "tiktok", "instagram", "facebook", "twitter", "x.com", "netflix",
    "twitch", "steam", "valorant", "genshin", "honkai", "roblox", "osu!", "league of legends",
)


class FocusCoach:
    """Tracks a timed focus block and emits at most one gentle nudge per sustained distraction."""

    def __init__(self, distractions=DEFAULT_DISTRACTIONS, grace_seconds=180.0, nudge_cooldown=420.0, clock=time.monotonic):
        self.distractions = tuple(d.lower() for d in distractions)
        self.grace_seconds = float(grace_seconds)
        self.nudge_cooldown = float(nudge_cooldown)
        self.clock = clock
        self._lock = threading.Lock()
        self.active = False
        self.label = ""
        self.started_at = 0.0
        self.ends_at = 0.0
        self.distracted_since = 0.0
        self.last_nudge = -1e9
        self.nudges = 0
        self.distracted_seconds = 0.0
        self._last_check = 0.0

    def start(self, minutes=25, label="focus"):
        minutes = max(1, min(240, int(round(float(minutes)))))
        now = self.clock()
        with self._lock:
            self.active = True
            self.label = str(label or "focus").strip()[:60]
            self.started_at = now
            self.ends_at = now + minutes * 60
            self.distracted_since = 0.0
            self.last_nudge = -1e9
            self.nudges = 0
            self.distracted_seconds = 0.0
            self._last_check = now
        return f"Started a {minutes}-minute {self.label} session, sir. I'll keep an eye on distractions."

    def stop(self):
        with self._lock:
            if not self.active:
                return "No focus session is running, sir."
            elapsed = max(1, int(round((self.clock() - self.started_at) / 60)))
            label = self.label
            nudges = self.nudges
            self.active = False
        note = " Zero distractions." if nudges == 0 else f" {nudges} gentle nudge{'s' if nudges != 1 else ''}."
        return f"Ended your {label} session after {elapsed} minute{'s' if elapsed != 1 else ''}.{note}"

    def is_distraction(self, app_name, window_title):
        haystack = f"{app_name or ''} {window_title or ''}".lower()
        return any(re.search(rf"(?:^|\b){re.escape(token)}(?:\b|$)", haystack) for token in self.distractions)

    def poll(self, app_name="", window_title="", now=None):
        """Returns None, ('nudge', text), or ('done', text)."""
        now = self.clock() if now is None else now
        with self._lock:
            if not self.active:
                return None
            dt = max(0.0, now - self._last_check)
            self._last_check = now
            if now >= self.ends_at:
                total_min = max(1, int(round((self.ends_at - self.started_at) / 60)))
                label = self.label
                nudges = self.nudges
                self.active = False
                note = " Great focus." if nudges == 0 else f" You had {nudges} distraction nudge{'s' if nudges != 1 else ''}."
                return ("done", f"Your {total_min}-minute {label} session is complete, sir.{note}")
            if self.is_distraction(app_name, window_title):
                self.distracted_seconds += dt
                if not self.distracted_since:
                    self.distracted_since = now
                if (now - self.distracted_since >= self.grace_seconds
                        and now - self.last_nudge >= self.nudge_cooldown):
                    self.last_nudge = now
                    self.nudges += 1
                    mins_left = max(1, int(round((self.ends_at - now) / 60)))
                    return ("nudge", f"Still in {self.label} mode, sir — about {mins_left} minutes left.")
            else:
                self.distracted_since = 0.0
            return None

    def status(self, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            if not self.active:
                return {"active": False}
            return {
                "active": True,
                "label": self.label,
                "remaining_seconds": max(0, int(round(self.ends_at - now))),
                "nudges": self.nudges,
            }
