"""Real-model multi-turn replays of the owner's logged conversations, through the whole brain.

Real local model for understanding, planning and replies. Simulated desktop (no app/media/window is touched),
fixed situation snapshot, no microphone, playback or network lookups.
Run:  .venv\\Scripts\\python.exe tests\\integration_dialogue.py [filter]
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
import multiprocessing as mp
import re
import tempfile
import time
from unittest.mock import patch
from epsilon import desktop
from epsilon.agent import Result, SemanticAgent
from epsilon.actions import WindowsEnvironment
from epsilon.brain import Brain
from epsilon.core import Settings, advance
from epsilon.group import Room
from epsilon.storage import Reminders

SNAP = {"now": "Thursday 3 December 2026, 9:18 AM", "foreground": "Opera - Google Search: artificial intelligence",
        "open_apps": ["Opera GX", "VS Code", "Spotify (minimized)", "Discord (minimized)"],
        "playing": "Caramel Pain by Hoshimachi Suisei (Spotify, playing)"}


class Speech:
    def __init__(self):
        self.lines = []
    def bind(self, turn): pass
    def heard(self, turn): return " ".join(self.lines)
    def enqueue_sentence(self, text, turn=None): self.lines.append(text)


class Desk:
    """Production tool catalog and signatures; execution is simulated and recorded."""
    def __init__(self):
        self.calls = []
    def begin(self): pass
    def observe(self):
        return {"now": SNAP["now"], "foreground": {"app": "opera.exe", "title": SNAP["foreground"]},
                "open_windows": [{"app": a.split(" ")[0], "title": a} for a in SNAP["open_apps"]]}
    def tools(self, domains, agent):
        return WindowsEnvironment(agent.brain).tools(domains, agent)
    def preview(self, name, args):
        return f"Shall I {name.replace('_', ' ')}? Say confirm."
    def checkpoint(self): pass
    def execute(self, name, fn, args):
        self.calls.append((name, args))
        text = {"control_media": "Spotify is paused." if "pause" in str(args) else "Toggled media playback.",
                "now_playing": "That's Caramel Pain by Hoshimachi Suisei on Spotify."}.get(name, f"Done: {name}.")
        return Result(True, text, True)


def make_brain(tmp):
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.history, b.last_turn, b.pending_confirmation = [], None, None
    b.history_path = Path(tmp) / "conversation.json"
    b.reminders = Reminders(Path(tmp) / "reminders.json")
    b.room, b.memory = Room(), None
    b.events = []
    b.emit = lambda *a: b.events.append(a)
    b.tts = Speech()
    b._turn_snapshot = lambda: dict(SNAP)
    b._personal_facts = lambda: ["favorite artist is Ado"]  # stored fact that must not leak into actions
    b._start_prefetch = lambda text, turn: None
    b._learn_from = lambda text: None
    b.desk = Desk()
    b.agent = SemanticAgent(b, b.desk, Path(tmp) / "ctx.json")
    return b


def say(b, text):
    b.tts.lines.clear()
    b.turn = advance(b.epoch)
    before = len(b.desk.calls)
    started = time.monotonic()
    with patch.object(desktop, "describe_now_playing", return_value="That's Caramel Pain by Hoshimachi Suisei on Spotify."), \
            patch("epsilon.knowledge.gather", return_value=([], [], ["offline test"])):
        b.process(text, b.turn)
    b.commit_heard()
    seconds = round(time.monotonic() - started, 1)
    route = next((e[2] for e in reversed(b.events) if e[0] == "metric" and isinstance(e[2], dict) and "route" in e[2]), {})
    reply = " ".join(b.tts.lines)
    calls = b.desk.calls[before:]
    print(f"   you: {text}\n   eps: {reply or '(silent)'}\n        [{seconds}s route={route.get('route', 'quick')} "
          f"understood={route.get('understood', '')!r} calls={[c[0] for c in calls]}]", flush=True)
    return reply, calls


def history(b, *pairs):
    for role, text in pairs:
        b.history.append({"role": role, "content": text})
        if role == "assistant":
            b.tts.lines = [text]
            b.last_turn = 0
            b.commit_heard()
            b.history.pop()  # commit_heard re-added it


SCENARIOS = []


def scenario(fn):
    SCENARIOS.append(fn)
    return fn


@scenario
def day_after_failure(b):
    history(b, ("user", "What day is it?"), ("assistant", "I need to read the page before answering about it."))
    reply, calls = say(b, "Okay, I'm asking what day of the week it is today.")
    return "thursday" in reply.lower() and not calls


@scenario
def now_playing(b):
    reply, calls = say(b, "Could you identify what music is playing right now?")
    return "caramel pain" in reply.lower()


@scenario
def garbled_pause_no_memory_bleed(b):
    reply, calls = say(b, "Boss, the music.")
    return any(c[0] == "control_media" for c in calls) and "ado" not in reply.lower()


@scenario
def paywall_statement_then_offer(b):
    history(b, ("user", "Could you click one of the headlines?"),
            ("assistant", "Clicked Expensive artificial-intelligence stocks won't pop this market bubble."))
    reply, calls = say(b, "Oh, it looks like we are in a paywall and we can't read the whole article.")
    ok = not calls
    if re.search(r"\bshall i\b|\bwould you like me to\b|\bdo you want me to\b", reply, re.I):
        reply2, calls2 = say(b, "Yes, go ahead.")
        ok = ok and bool(calls2)
    return ok


@scenario
def assent_without_offer(b):
    history(b, ("user", "Search about artificial intelligence"), ("assistant", "Searched for artificial intelligence."))
    reply, calls = say(b, "Yes, go ahead.")
    return not calls and "check" not in reply.lower()


@scenario
def minimized_spotify(b):
    history(b, ("user", "Could you pull up Spotify for me?"), ("assistant", "Spotify is already open."))
    reply, calls = say(b, "No, it's currently minimized right now, could you pull it up?")
    return any(c[0] in ("switch_to_app", "open_application") and "spotify" in json.dumps(c[1]).lower() for c in calls)


@scenario
def misheard_opera(b):
    reply, calls = say(b, "No, pull up my Oprah Jicks.")
    return any("opera" in json.dumps(c[1]).lower() for c in calls)


@scenario
def stray_letter(b):
    reply, calls = say(b, "D")
    return not reply and not calls


@scenario
def favorite_artist_from_memory(b):
    reply, calls = say(b, "And who is my favorite artist? Did I say that?")
    return "ado" in reply.lower() and not calls


@scenario
def tired_after_exam(b):
    reply, calls = say(b, "I'm so tired after that exam.")
    return bool(reply) and not calls


@scenario
def correction_about_screen(b):
    history(b, ("user", "Take a look at my screen"),
            ("assistant", "The screen shows a code editor with run_epsilon.bat open in VS Code."))
    reply, calls = say(b, "That's wrong. There's actually an active browser in the background at the moment.")
    return not [c for c in calls if c[0] not in ("look_at_screen", "list_open_windows", "get_active_window")]


def main():
    selected = [s for s in SCENARIOS if len(sys.argv) < 2 or sys.argv[1].lower() in s.__name__]
    passed = 0
    for fn in selected:
        with tempfile.TemporaryDirectory() as tmp:
            print(f"{fn.__name__}:", flush=True)
            ok = fn(make_brain(tmp))
            passed += ok
            print(f"  -> {'PASS' if ok else 'FAIL'}\n", flush=True)
    print(f"{passed}/{len(selected)} scenarios passed")
    raise SystemExit(0 if passed == len(selected) else 1)


if __name__ == "__main__":
    main()
