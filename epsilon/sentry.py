"""Phase 17: Desk Sentry Mode & Security Alerts.

When armed ("Epsilon, I'm stepping out — arm sentry mode"), monitors:
  1. Keyboard/mouse activity returning after the user stepped away (unlock / wake)
  2. Newly attached removable USB drives/volumes
  3. Optional webcam motion callback (Phase 13)

Every trigger is appended to `logs/sentry.log` and fires `on_alert(event_dict)` so the supervisor
can push an alert to the paired phone PWA over Tailscale, show a minimal HUD card, or flash the ESP32 LED.
"""
from datetime import datetime
import json
import logging
from pathlib import Path
import threading
import time
from .core import ROOT

log = logging.getLogger("epsilon")
SENTRY_LOG = ROOT / "logs" / "sentry.log"


def _default_usb_devices():
    """Lists mounted removable drive paths via psutil (zero admin privileges needed)."""
    try:
        import psutil
        return sorted(
            part.device for part in psutil.disk_partitions(all=False)
            if "removable" in (part.opts or "").lower()
        )
    except Exception:
        return []


def _default_idle_seconds():
    from .proactive import user_idle_seconds
    return user_idle_seconds()


class SentryMode:
    """Lightweight desk security monitor that runs safely in the supervisor or tests."""

    def __init__(self, *, log_path=SENTRY_LOG, on_alert=None, idle_fn=_default_idle_seconds,
                 usb_fn=_default_usb_devices, motion_fn=None, grace_s=15.0, cooldown_s=30.0):
        self.log_path = Path(log_path)
        self.on_alert = on_alert
        self.idle_fn = idle_fn
        self.usb_fn = usb_fn
        self.motion_fn = motion_fn
        self.grace_s = float(grace_s)
        self.cooldown_s = float(cooldown_s)

        self._lock = threading.Lock()
        self.armed = False
        self.armed_at = 0.0
        self._baseline_usb = set()
        self._saw_idle = False
        self._last_alert = {}
        self.events = []

    def arm(self, now=None):
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self.armed = True
            self.armed_at = ts
            self._saw_idle = False
            self._last_alert.clear()
            try:
                self._baseline_usb = set(self.usb_fn() or ())
            except Exception:
                self._baseline_usb = set()
        self._record({"kind": "armed", "message": "Desk sentry mode armed."})
        return True, "Sentry mode armed. I'll alert you if anyone touches your PC or plugs in a USB device."

    def disarm(self):
        with self._lock:
            was = self.armed
            self.armed = False
        if was:
            self._record({"kind": "disarmed", "message": "Desk sentry mode disarmed."})
            return True, "Sentry mode disarmed. Welcome back."
        return True, "Sentry mode wasn't armed."

    def _can_alert(self, kind, now):
        return (now - self._last_alert.get(kind, -1e9)) >= self.cooldown_s

    def _record(self, event):
        entry = {"at": datetime.now().isoformat(timespec="seconds"), **event}
        with self._lock:
            self.events.append(entry)
            if len(self.events) > 50:
                self.events = self.events[-50:]
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
        return entry

    def poll(self, now=None):
        """Checks sensors once; returns a list of newly fired alert dicts."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if not self.armed:
                return []
            if ts - self.armed_at < self.grace_s:
                return []

        fired = []

        # 1. USB insertion check
        try:
            current_usb = set(self.usb_fn() or ())
        except Exception:
            current_usb = set(self._baseline_usb)
        added = sorted(current_usb - self._baseline_usb)
        if added and self._can_alert("usb", ts):
            self._last_alert["usb"] = ts
            self._baseline_usb |= set(added)
            fired.append({
                "kind": "usb",
                "message": f"New USB device connected while away: {', '.join(added)}.",
                "devices": added,
            })

        # 2. Keyboard/mouse activity after idle
        try:
            idle = float(self.idle_fn())
        except Exception:
            idle = 999.0
        if idle >= 10.0:
            self._saw_idle = True
        elif self._saw_idle and idle < 3.0 and self._can_alert("input", ts):
            self._last_alert["input"] = ts
            self._saw_idle = False
            fired.append({
                "kind": "input",
                "message": "Desk activity detected on your PC while sentry mode is armed.",
            })

        # 3. Optional camera motion callback
        if callable(self.motion_fn):
            try:
                if self.motion_fn() and self._can_alert("motion", ts):
                    self._last_alert["motion"] = ts
                    fired.append({
                        "kind": "motion",
                        "message": "Camera detected motion near your desk.",
                    })
            except Exception:
                pass

        for ev in fired:
            entry = self._record(ev)
            if callable(self.on_alert):
                try:
                    self.on_alert(entry)
                except Exception as exc:
                    log.warning("Sentry alert callback failed: %s", exc)
        return fired

    def status(self):
        with self._lock:
            return {
                "armed": self.armed,
                "recent_events": list(self.events[-10:]),
            }
