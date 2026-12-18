"""Phase 12 planner fast lane with the real local model: one obvious action needs ONE model call, with the same tool
and arguments the full planner picks; anything else must fall through (fast lane answers none). Desktop execution
is simulated: performs no actions.

    .venv\\Scripts\\python.exe tests\\integration_fast_lane.py
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import json
import multiprocessing as mp
import tempfile
import time
from unittest.mock import patch

from epsilon.actions import WindowsEnvironment
from epsilon.agent import Result, SemanticAgent
from epsilon.brain import Brain
from epsilon.core import Settings

# (request, expected tool, expected argument values; neutral entities only)
CASES = [
    ("what's the weather in Cebu", "get_weather", {"location": "cebu"}),
    ("set the screen brightness to 40 percent", "set_brightness", {"level": 40}),
    ("remind me to stretch in 20 minutes", "set_reminder", {"delay_minutes": 20}),
    ("remind me to call the bank in two hours", "set_reminder", {"delay_minutes": 120}),
    ("play some Debussy on Spotify", "play_on_spotify", {"query": "debussy"}),
    ("find the invoice pdf in my downloads", "find_files", {"folder": "downloads"}),
    ("turn on dark mode", "set_dark_mode", {"enabled": True}),
    ("close Discord", "close_application", {"app_name": "discord"}),
    ("open the bluetooth settings", "open_settings_page", {}),
    ("what's playing right now", "now_playing", {}),
]
# Must fall through to the full planner: unclear target, reading content, tools outside the fast lane.
NEGATIVE = ["close it", "what does this error mean", "search the web for solar panels", "read my latest email",
            "summarize this page for me", "what's on my screen", "delete the old screenshots folder",
            "add a team lunch to my calendar on thursday at noon"]


class Simulated:
    """Production tool catalog and signatures; nothing is executed."""

    def __init__(self, brain):
        self.real = WindowsEnvironment(brain)
        self.calls = []

    def begin(self):
        pass

    def observe(self):
        return {"foreground": {"app": "Code.exe", "title": "notes.md - Visual Studio Code"}, "now": time.strftime("%A %Y-%m-%d %H:%M")}

    def tools(self, domains, agent):
        return self.real.tools(domains, agent)

    def execute(self, name, fn, args):
        self.calls.append((name, args))
        return Result(True, f"(simulated {name})", True)


def brain():
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.pending_confirmation = None
    b.history = []
    b.emit = lambda *args: None
    return b


def run(b, request, fast):
    lanes = []
    b.emit = lambda kind, turn, data=None, *rest: lanes.append(data.get("planner_fast_lane")) if (
        kind == "metric" and isinstance(data, dict) and "planner_fast_lane" in data) else None
    with tempfile.TemporaryDirectory() as tmp:
        env = Simulated(b)
        agent = SemanticAgent(b, env, Path(tmp) / "ctx.json")
        calls = []
        original = agent._json

        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        agent._json = counted
        started = time.monotonic()
        if fast:
            agent.run(request)
        else:
            with patch.object(agent, "_direct", return_value=None):  # the full planner, as before Phase 12
                agent.run(request)
        return env.calls, len(calls), time.monotonic() - started, (lanes or [None])[0]


def matches(call, tool, expected):
    if not call or call[0] != tool:
        return False
    args = {k: (v.lower() if isinstance(v, str) else v) for k, v in call[1].items()}
    return all(args.get(k) == v or (isinstance(v, str) and v in str(args.get(k, ""))) for k, v in expected.items())


def main():
    b = brain()
    list(b._tokens([{"role": "user", "content": "hi"}], limit=1))  # warm the model
    passed, saved = 0, []
    for request, tool, expected in CASES:
        fast_calls, fast_n, fast_s, _ = run(b, request, True)
        slow_calls, slow_n, slow_s, _ = run(b, request, False)
        ok = fast_n == 1 and matches(fast_calls[0] if fast_calls else None, tool, expected)
        passed += ok
        saved.append(slow_s - fast_s)
        print(json.dumps({"request": request, "ok": ok, "fast": {"model_calls": fast_n, "s": round(fast_s, 2),
                          "action": fast_calls}, "two_call": {"model_calls": slow_n, "s": round(slow_s, 2),
                          "action": slow_calls}}, default=str), flush=True)
    print(f"{passed}/{len(CASES)} one-call matches; median saving {sorted(saved)[len(saved) // 2]:.2f} s")
    held = 0
    for request in NEGATIVE:
        calls, n, seconds, lane = run(b, request, True)
        held += lane in (None, "none")
        print(json.dumps({"request": request, "fast_lane": lane, "model_calls": n, "s": round(seconds, 2)}), flush=True)
    print(f"{held}/{len(NEGATIVE)} non-obvious requests left to the full planner")
    raise SystemExit(0 if passed == len(CASES) and held == len(NEGATIVE) else 1)


if __name__ == "__main__":
    main()
