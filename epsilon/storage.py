"""Atomic local state writes. Reminders stay dormant while Epsilon is asleep."""
import json
from pathlib import Path
import time
import uuid


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, data):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class Reminders:
    """Reminders, countdown timers and alarms ("kind"; reminders written before Phase 12 have none)."""

    def __init__(self, path):
        self.path = Path(path)

    def add(self, text: str, delay_minutes: float) -> str:
        """Remind the user of text after delay_minutes."""
        minutes = float(delay_minutes)
        if not 0 < minutes <= 525600:
            return "Please choose a reminder delay between zero and one year."
        items = read_json(self.path, [])
        items.append({"id": uuid.uuid4().hex, "text": str(text),
                      "trigger_time": time.time() + minutes*60, "done": False})
        write_json(self.path, items)
        return f"Reminder set for {text} in {minutes:g} minutes."

    def _put(self, kind, trigger_time, label, **extra):
        items = read_json(self.path, [])
        item = {"id": uuid.uuid4().hex, "kind": kind, "label": label, "trigger_time": trigger_time, "done": False,
                **extra}
        from .timers import name_of
        item["text"] = name_of(item)
        items.append(item)
        write_json(self.path, items)
        return item

    def set_timer(self, minutes: float, label: str = "") -> str:
        """Start a countdown timer of minutes (90 seconds = 1.5), optionally named ('laundry'). It survives standby."""
        from .timers import MAX_SECONDS, spoken_duration
        seconds = round(float(minutes) * 60)
        if not 0 < seconds <= MAX_SECONDS:
            return "Timers can run from a second up to a day, sir."
        item = self._put("timer", time.time() + seconds, " ".join(str(label or "").split())[:40], seconds=seconds)
        return f"{item['text'][0].upper() + item['text'][1:]} set for {spoken_duration(seconds)}, sir."

    def set_alarm(self, at: str, label: str = "") -> str:
        """Set an alarm for a clock time ('7:30 am', '6 pm', 'noon', 'tomorrow 6:00'). It survives standby."""
        from .timers import parse_clock
        when = parse_clock(at)
        if when is None:
            return "What time should the alarm go off, sir?"
        return self.alarm_at(when, label)

    def alarm_at(self, when, label=""):
        """An alarm at a datetime already worked out (the instant path)."""
        from .timers import clock_text
        item = self._put("alarm", when.timestamp(), " ".join(str(label or "").split())[:40])
        return f"{item['text'][0].upper() + item['text'][1:]} set for {clock_text(when)}, sir."

    def timers(self):
        """Pending timers and alarms, soonest first."""
        return sorted((item for item in read_json(self.path, [])
                       if not item.get("done") and item.get("kind") in ("timer", "alarm")),
                      key=lambda item: float(item.get("trigger_time", 0)))

    def timer_status(self) -> str:
        """How long is left on each running timer, and when each alarm is set for."""
        from .timers import describe
        return describe(self.timers(), time.time())

    def cancel_timer(self, label: str = "", kind: str = "") -> str:
        """Cancel a timer or alarm by its name; 'all' cancels every one; empty cancels the only one running."""
        from .timers import name_of
        items = read_json(self.path, [])
        kinds = (kind,) if kind in ("timer", "alarm") else ("timer", "alarm")
        pending = [item for item in items if not item.get("done") and item.get("kind") in kinds]
        wanted = " ".join(str(label or "").lower().split())
        if wanted == "all":
            chosen = pending
        elif wanted:
            chosen = [item for item in pending if wanted in str(item.get("label", "")).lower()
                      or wanted in name_of(item).lower()]
        else:
            chosen = pending if len(pending) == 1 else []
        what = kind or "timer or alarm"
        if not pending:
            return f"There's no {what} running, sir."
        if not chosen:
            names = ", ".join(name_of(item) for item in pending)
            return f"Which one, sir? I have: {names}."
        for item in chosen:
            item["done"] = True
        write_json(self.path, items)
        return "Cancelled " + (", ".join(name_of(item) for item in chosen)) + ", sir."

    def list(self):
        items = [item for item in read_json(self.path, []) if not item.get("done")]
        if not items:
            return "You have no pending reminders."
        return ". ".join(f"{i+1}: {item['text']}" for i, item in enumerate(items))

    def cancel(self, query):
        items = read_json(self.path, [])
        pending = [item for item in items if not item.get("done")]
        selected = []
        if str(query).isdigit():
            index = int(query)-1
            selected = pending[index:index+1] if index >= 0 else []
        else:
            selected = [item for item in pending if query.lower() in item["text"].lower()]
        if len(selected) != 1:
            return "Please name one reminder or use its number from list reminders."
        selected[0]["done"] = True
        write_json(self.path, items)
        return f"Cancelled the reminder for {selected[0]['text']}."

    def due(self, within=0.0):
        """Items whose time has come (or comes within `within` seconds: the standby wake starts early)."""
        return [item for item in read_json(self.path, [])
                if not item.get("done") and item.get("trigger_time", 0) <= time.time() + within]

    def next_trigger(self, after=None):
        """Epoch seconds of the soonest pending item still to come (after `after`, default now), or None."""
        after = time.time() if after is None else after
        times = [float(item.get("trigger_time", 0)) for item in read_json(self.path, []) if not item.get("done")]
        times = [t for t in times if t > after]
        return min(times) if times else None

    def delivered(self, item):
        items = read_json(self.path, [])
        for existing in items:
            if existing.get("text") == item.get("text") and existing.get("trigger_time") == item.get("trigger_time"):
                existing["done"] = True
        write_json(self.path, items)
