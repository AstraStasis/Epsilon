"""Architecture Upgrade: Event-Driven Unified World State.

Maintains a live, thread-safe, timestamped and provenance-tagged view of the user's workspace
(foreground window, open apps, browser tab, media playback, active artifact, timers, camera,
ESP32 room telemetry, focus session, sentry state, and recent tool outcomes).

Instead of re-polling slow Win32/UIA APIs from scratch on every turn, `WorldState.snapshot()`
returns the latest observed state in microseconds with freshness metadata (`age_s`, `source`).
Top-level imports stay strictly lightweight so both the supervisor and awake worker can use it.
"""
import copy
from datetime import datetime
import logging
import threading
import time

log = logging.getLogger("epsilon")

KNOWN_DOMAINS = (
    "foreground", "open_apps", "browser", "media", "active_artifact",
    "timers", "camera", "hardware_env", "focus", "sentry", "recent_actions",
)


class WorldState:
    """Thread-safe event-driven observation store with provenance and TTL-aware snapshots."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._entries = {}      # key -> {"value", "source", "at", "wall_at", "confidence"}
        self._subscribers = []  # [callable(key, entry)]
        self._stop = threading.Event()
        self._thread = None

    def update(self, key, value, *, source="system", confidence=1.0):
        """Records a new timestamped observation for `key` and notifies subscribers on change."""
        k = str(key or "").strip()
        if not k:
            return None
        now_mono = self._clock()
        entry = {
            "value": copy.deepcopy(value),
            "source": str(source or "system"),
            "at": now_mono,
            "wall_at": time.time(),
            "confidence": max(0.0, min(1.0, float(confidence))),
        }
        changed = False
        with self._lock:
            prev = self._entries.get(k)
            changed = prev is None or prev.get("value") != value
            self._entries[k] = entry
            subs = list(self._subscribers) if changed else []
        for fn in subs:
            try:
                fn(k, copy.deepcopy(entry))
            except Exception as exc:
                log.debug("WorldState subscriber error: %s", exc)
        return entry

    def get(self, key, default=None, *, max_age_s=None):
        """Returns the latest observed value for `key`, or `default` if absent/stale."""
        now_mono = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return default
            if max_age_s is not None and (now_mono - entry["at"]) > float(max_age_s):
                return default
            return copy.deepcopy(entry["value"])

    def get_entry(self, key):
        """Returns full entry `{value, source, at, wall_at, confidence, age_s}` or None."""
        now_mono = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            out = copy.deepcopy(entry)
            out["age_s"] = round(max(0.0, now_mono - entry["at"]), 2)
            return out

    def clear(self, key=None):
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)

    def subscribe(self, fn):
        if callable(fn):
            with self._lock:
                self._subscribers.append(fn)

    def snapshot(self, *, max_age_s=None, include_provenance=False):
        """Returns an instant, non-blocking dict snapshot of all fresh world observations."""
        now_mono = self._clock()
        out = {"now": datetime.now().strftime("%A %d %B %Y, %I:%M %p").replace(" 0", " ")}
        provenance = {}
        with self._lock:
            items = list(self._entries.items())
        for key, entry in items:
            age = max(0.0, now_mono - entry["at"])
            if max_age_s is not None and age > float(max_age_s):
                continue
            out[key] = copy.deepcopy(entry["value"])
            if include_provenance:
                provenance[key] = {
                    "source": entry["source"],
                    "age_s": round(age, 2),
                    "confidence": entry["confidence"],
                }
        if include_provenance:
            out["_provenance"] = provenance
        return out

    def start(self, probes, interval=1.5):
        """Runs lightweight background probes `{key: callable}` on a daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        probe_map = dict(probes or {})
        step = max(0.25, float(interval))

        def _loop():
            while not self._stop.is_set():
                for key, fn in probe_map.items():
                    if self._stop.is_set():
                        break
                    try:
                        val = fn()
                        if val is not None:
                            self.update(key, val, source=f"probe:{key}")
                    except Exception:
                        pass
                self._stop.wait(step)

        self._thread = threading.Thread(target=_loop, daemon=True, name="epsilon-worldstate")
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)
        self._thread = None


WORLD_STATE = WorldState()
