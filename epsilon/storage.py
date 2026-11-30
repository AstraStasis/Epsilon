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
    def __init__(self, path):
        self.path = Path(path)

    def add(self, text, minutes):
        minutes = float(minutes)
        if not 0 < minutes <= 525600:
            return "Please choose a reminder delay between zero and one year."
        items = read_json(self.path, [])
        items.append({"id": uuid.uuid4().hex, "text": str(text),
                      "trigger_time": time.time() + minutes*60, "done": False})
        write_json(self.path, items)
        return f"Reminder set for {text} in {minutes:g} minutes."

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

    def due(self):
        return [item for item in read_json(self.path, [])
                if not item.get("done") and item.get("trigger_time", 0) <= time.time()]

    def delivered(self, item):
        items = read_json(self.path, [])
        for existing in items:
            if existing.get("text") == item.get("text") and existing.get("trigger_time") == item.get("trigger_time"):
                existing["done"] = True
        write_json(self.path, items)
