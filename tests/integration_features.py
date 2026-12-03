"""Real local-model routing + planning for the new features, with simulated execution (no desktop/Google actions).

Run:  .venv\\Scripts\\python.exe tests\\integration_features.py [filter]
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
import multiprocessing as mp
import tempfile
import time
from epsilon.agent import SemanticAgent, Result
from epsilon.actions import WindowsEnvironment
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.group import Room

from datetime import date, datetime, timedelta
from epsilon.agent import upcoming_dates
NOW = datetime.now().strftime("%A %Y-%m-%d %H:%M")
TODAY = date.today()
TOMORROW = (TODAY + timedelta(days=1)).isoformat()
FRIDAY = upcoming_dates(TODAY)["friday"] if TODAY.weekday() != 4 else (TODAY + timedelta(days=7)).isoformat()
NOTEPAD = {"app": "Notepad.exe", "title": "*#include <iostream> - Notepad", "hwnd": 11}
CODE = {"app": "Code.exe", "title": "main.py - Epsilon - Visual Studio Code", "hwnd": 12}


class Simulated:
    def __init__(self, foreground):
        self.foreground, self.calls = foreground, []

    def begin(self):
        pass

    def observe(self):
        return {"now": NOW, "foreground": self.foreground, "task_window": self.foreground,
                "open_windows": [{"app": self.foreground["app"], "title": self.foreground["title"]}]}

    def tools(self, domains, agent):
        return WindowsEnvironment(agent.brain).tools(domains, agent)  # production catalog and signatures

    def preview(self, name, args):
        if name == "calendar_delete_event":  # mirror the real resolver: 'that' = the event just created
            from epsilon.google_apps import GoogleApps
            apps = GoogleApps({"google_events": [{"id": "e1", "label": "Game time", "start": f"{TODAY.isoformat()} 15:00"}]})
            return apps.preview(name, args)
        if name == "calendar_move_event":  # the owner's real situation on 1 December
            from epsilon.google_apps import GoogleApps
            apps = GoogleApps({"google_events": [
                {"id": "r", "label": "Rascal Does Not Dream of a Dear Friend", "start": f"{TOMORROW} 12:00:00+08:00"},
                {"id": "c", "label": "Cinema", "start": f"{TOMORROW} 18:00:00+08:00"}]})
            return apps.preview(name, args)
        return f"About to {name} {json.dumps(args)}. Say confirm."

    def execute(self, name, fn, args):
        self.calls.append((name, args))
        text = {"look_at_screen": "A Python traceback: NameError, name 'x' is not defined.",
                "get_time": "It is 10:30 AM."}.get(name, f"Simulated {name}.")
        return Result(True, text, True)


def has(name, **checks):
    def test(calls):
        for tool, args in calls:
            if tool == name and all(check(str(args.get(key, ""))) for key, check in checks.items()):
                return True
        return False
    test.label = name
    return test


def never(*names):
    def test(calls):
        return not any(tool in names for tool, _ in calls)
    test.label = "never " + "/".join(names)
    return test


def any_of(*tests):
    def test(calls):
        return any(t(calls) for t in tests)
    test.label = " or ".join(t.label for t in tests)
    return test


CASES = [
    # (request, foreground, history, expectations, needs confirmation)
    ("Just save this particular notepad as a hello world C++ file and run it", NOTEPAD,
     [("user", "open a notepad and code me a simple hello world program in c++"),
      ("assistant", "[Tool report] Opened Notepad. Wrote the text in Notepad.")],
     [has("save_document", path=lambda p: p.lower().endswith(".cpp")), has("run_file"),
      never("compose_document", "write_previous")], False),
    ("ugh I can barely hear anything", CODE, [],
     [any_of(has("adjust_system_volume"), has("set_system_volume"), has("control_media", action=lambda a: "up" in a))], False),
    ("it's way too bright, my eyes hurt", CODE, [], [has("set_brightness")], False),
    ("what's on my calendar tomorrow", CODE, [],
     [has("calendar_events", start_date=lambda d: d in (TOMORROW, "tomorrow"))], False),
    ("did anyone email me", CODE, [], [has("gmail_inbox")], False),
    ("put a dentist appointment in my calendar for friday at 3pm", CODE, [],
     [has("calendar_add_event", start=lambda s: FRIDAY in s and "15:00" in s)], False),
    ("add buy milk to my to-do list", CODE, [], [has("tasks_add", title=lambda t: "milk" in t.lower())], False),
    ("email bob@example.com and tell him I'll be ten minutes late to the meeting", CODE, [], [], True),
    ("what does this error mean", CODE, [], [has("look_at_screen")], False),
    ("Did you check my email and check for any converge billing statement?", CODE, [],
     [has("gmail_search", keywords=lambda k: "converge" in k.lower())], False),
    ("find the email from my landlord about the rent", CODE, [],
     [has("gmail_search", keywords=lambda k: "rent" in k.lower() or "landlord" in k.lower())], False),
    ("Okay delete that schedule.", CODE,
     [("user", "Game time at 3pm today, schedule it in Google Calendar"),
      ("assistant", "[Tool report] Added Game time to your calendar for today at 3 PM.")],
     [], "calendar_delete_event"),
    ("So I want you to change the schedule for tomorrow about the cinema that was 6pm, change that to 12pm.", CODE,
     [], [], ("calendar_move_event", lambda reply: "Cinema" in reply and "to tomorrow at 12 PM" in reply)),
    ("open notepad and write a hello world program in python", CODE, [],
     [has("open_application", app_name=lambda a: "notepad" in a.lower()), has("compose_document"),
      never("save_document", "write_previous", "run_file")], False),
]


def brain():
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.pending_confirmation = None
    b.emit = lambda *args: None
    b.room = Room()
    b.history = []
    b.tts = type("Silent", (), {"enqueue_sentence": lambda self, *a, **k: None})()
    return b


def main():
    selected = [c for c in CASES if len(sys.argv) < 2 or sys.argv[1].lower() in c[0].lower()]
    passed = 0
    b = brain()
    with tempfile.TemporaryDirectory() as tmp:
        for i, (request, foreground, history, expectations, confirm) in enumerate(selected):
            b.history = [{"role": r, "content": c} for r, c in history] + [{"role": "user", "content": request}]
            b.pending_confirmation = None
            env = Simulated(foreground)
            agent = SemanticAgent(b, env, Path(tmp) / f"{i}.json")
            b.agent = agent
            started = time.monotonic()
            b._snap, b._offer, b._last_said = None, None, ""  # each case is a fresh turn with its own situation
            routed = b._route(request) == "tool"
            # As in production: the planner gets the understood request, guards also see the original words.
            resolved = (getattr(b, "_understood", None) or {}).get("request") or request
            reply = (agent.run(resolved, original=request) if resolved != request else agent.run(request)) if routed else None
            seconds = time.monotonic() - started
            ok = routed and all(e(env.calls) for e in expectations)
            if confirm:
                pending = b.pending_confirmation
                wanted, says = (confirm if isinstance(confirm, tuple) else
                                (confirm if isinstance(confirm, str) else "gmail_send", lambda r: True))
                ok = (routed and pending is not None and getattr(pending[1], "__name__", "") == wanted
                      and not [c for c in env.calls if c[0] in ("calendar_move_event", "calendar_delete_event", "gmail_send")]
                      and "confirm" in (reply or "").lower() and says(reply or ""))
            passed += ok
            print(json.dumps({"ok": ok, "seconds": round(seconds, 1), "request": request, "routed": routed,
                              "understood": resolved if routed else "", "calls": env.calls,
                              "reply": (reply or "")[:160]}), flush=True)
    print(f"{passed}/{len(selected)} passed")
    raise SystemExit(0 if passed == len(selected) else 1)


if __name__ == "__main__":
    main()
