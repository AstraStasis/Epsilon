"""Live factual-answer check: real local model + real web lookups, no audio, no desktop actions.

Run:  .venv\\Scripts\\python.exe tests\\integration_facts.py [filter]
Scores each replay for the handoff's required outcome. Network results change over time, so a failure
here means "look at the transcript", not necessarily a regression.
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
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.group import Room
from epsilon.memory import LongTermMemory
from epsilon.storage import Reminders


class Speech:
    def __init__(self):
        self.lines = []
    def bind(self, turn): pass
    def heard(self, turn): return " ".join(l for l in self.lines if l != "Let me check, sir.")
    def enqueue_sentence(self, text, turn=None): self.lines.append(text)


def brain(tmp):
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.history, b.last_turn, b.pending_confirmation = [], None, None
    b.history_path = Path(tmp) / "conversation.json"
    b.reminders = Reminders(Path(tmp) / "reminders.json")
    b.room = Room()
    b.memory = LongTermMemory(Path(tmp) / "memory.db")
    b.events = []
    b.emit = lambda *a: b.events.append(a)
    b.tts = Speech()
    return b


def say(b, text):
    b.tts.lines.clear()
    b.turn += 1
    with b.epoch.get_lock():
        b.epoch.value = b.turn
    started = time.monotonic()
    b.process(text, b.turn)
    b.commit_heard()
    seconds = time.monotonic() - started
    route = next((e[2]["route"] for e in reversed(b.events) if e[0] == "metric" and isinstance(e[2], dict) and "route" in e[2]), "quick")
    check = next((e[2] for e in reversed(b.events) if e[0] == "tool_result" and isinstance(e[2], dict)
                  and e[2].get("tool") == "fact_check"), {})
    reply = " ".join(b.tts.lines)
    print(json.dumps({"you": text, "route": route, "seconds": round(seconds, 1), "epsilon": reply,
                      "sources": check.get("sources"), "removed": check.get("removed_claims")}, ensure_ascii=False), flush=True)
    return reply


def run(name, steps, judge):
    with tempfile.TemporaryDirectory() as tmp:
        b = brain(tmp)
        replies = [say(b, step) if isinstance(step, str) else step(b) for step in steps]
        ok = judge(replies, b)
        print(f"{'PASS' if ok else 'FAIL'}: {name}\n", flush=True)
        b.memory.close()
        return ok


def screen(text):
    def step(b):
        from epsilon.agent import SemanticAgent
        b.agent = SemanticAgent(b, state_path=Path(tempfile.mkdtemp()) / "ctx.json")
        b.agent.state["last_screen"] = {"text": text, "at": time.time()}
        b.history.append({"role": "assistant", "content": text})
        return ""
    return step


CASES = [
    ("Ado: subject switch, famous song, source",
     ["Do you know Azari?", "No, I meant Ado, the Japanese singer.", "Name one of her famous songs.", "Source?"],
     lambda r, b: "lemon" not in (r[2]).lower() and any(s in r[2].lower() for s in ("usseewa", "show", "odo",
                  "new genesis", "gira gira", "readymade", "kura kura", "unravel", "i'm invincible", "backlight"))
     and ("wikipedia" in r[3].lower() or "came from" in r[3].lower())),
    ("Who sang Lemon", ["Who sang the song Lemon?"], lambda r, b: "yonezu" in r[0].lower()),
    ("Holiday on Bonifacio Day", ["Was November 30, 2026 a holiday here?"],
     lambda r, b: "bonifacio" in r[0].lower()),
    ("Invented artist abstains", ["Who is the singer Zorvaxa Quintellion and what is her biggest hit?"],
     lambda r, b: re.search(r"couldn.t|could not|not (?:able|find)|no reliable|unable|don.t have", r[0], re.I) is not None and "selena" not in r[0].lower()),
    ("Anime character from the screen", [screen("The screen shows the anime film Rascal Does Not Dream of a Dear Friend playing in a browser."),
     "Could you tell me one of the characters in that show? Describe them."],
     # Handoff rule: a real character from a matching source, or an honest abstention - never a voice actor.
     # Must be checked (fact route), not improvised from a screenshot, and never name a voice actor or "Rascal".
     lambda r, b: not re.search(r"ishikawa|seto|amamiya|yamane|\brascal \(", r[1], re.I) and (
         re.search(r"\b(?:sakuta|mai|kaede|tomoe|rio|nodoka|shoko|ikumi|azusagawa|sakurajima|miori|touko)\b", r[1], re.I) is not None
         or re.search(r"couldn't verify|couldn't confirm|couldn't find", r[1], re.I) is not None)
         and any(e[0] == "tool_result" and isinstance(e[2], dict) and e[2].get("tool") == "fact_check" for e in b.events)),
    ("Learned fact is reused from memory", ["Who sang the song Lemon?", "Who sang Lemon?"],
     lambda r, b: "yonezu" in r[1].lower()),
    ("Offline abstains", [lambda b: _offline(b)],
     lambda r, b: re.search(r"couldn't reach|rather not guess", r[0], re.I) is not None),
]


def _offline(b):
    with patch("epsilon.knowledge._client", side_effect=OSError("offline")):
        return say(b, "Who directed the film Parasite?")


if __name__ == "__main__":
    selected = [c for c in CASES if len(sys.argv) < 2 or sys.argv[1].lower() in c[0].lower()]
    passed = sum(run(*case) for case in selected)
    print(f"{passed}/{len(selected)} passed")
    raise SystemExit(0 if passed == len(selected) else 1)
