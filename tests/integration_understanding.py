"""Real-model check of conversation understanding on turns taken from the owner's logs (Dec 1-3, 2026).

No microphone, playback, desktop actions or network. Synthetic situations stand in for the live snapshot.
Run:  .venv\\Scripts\\python.exe tests\\integration_understanding.py [filter]
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import multiprocessing as mp
import time
from epsilon import understanding
from epsilon.brain import Brain
from epsilon.core import Settings

SPOTIFY_PLAYING = {"playing": "Caramel Pain by Hoshimachi Suisei (Spotify, playing)",
                   "open_apps": ["Spotify", "Opera", "VS Code"], "foreground": "Opera - YouTube"}
NOW = {"now": "Thursday 3 December 2026, 9:18 AM"}


def h(*pairs):
    return [{"role": role, "content": text} for role, text in pairs]


# (name, situation, history, epsilon_said, offer, user text, expected routes, request check)
CASES = [
    ("day question", NOW, [], "", "", "How about the day? What day is it right now?", {"state"}, None),
    ("day after failure", NOW, h(("user", "What day is it?"), ("assistant", "I need to read the page.")),
     "I need to read the page.", "", "What do you mean read the page? Just tell me what day is it right now.", {"state"}, None),
    ("what is playing", SPOTIFY_PLAYING, [], "", "", "Could you identify what music is playing right now?", {"state"}, None),
    ("garbled pause", SPOTIFY_PLAYING, [], "", "", "Boss, the music.", {"tool"},
     lambda r: "pause" in r.lower() and "ado" not in r.lower()),
    ("paywall statement", {"foreground": "Opera - MarketWatch article"}, h(("user", "Click one of the headlines"),
     ("assistant", "Clicked the article about AI stocks.")), "Clicked the article about AI stocks.", "",
     "Oh, it looks like we are in a paywall and we can't read the whole article.", {"chat"}, None),
    ("correction no action", {"foreground": "Opera - MarketWatch article"}, h(("assistant", "Scrolled down.")),
     "Scrolled down.", "", "I didn't say scroll down. I just said we are limited by a paywall.", {"chat"}, None),
    ("assent to offer", {"foreground": "Opera - Google Search"}, h(("assistant", "I only have the search results open. Shall I open the first result and read it?")),
     "I only have the search results open. Shall I open the first result and read it?",
     "open the first result and read it", "Yes, go ahead.", {"tool"}, lambda r: "first" in r.lower() or "result" in r.lower()),
    ("assent nothing pending", NOW, h(("assistant", "Searched for artificial intelligence.")),
     "Searched for artificial intelligence.", "", "Yes, go ahead.", {"chat", "ignore"}, None),
    ("minimized spotify", {"open_apps": ["Spotify (minimized)", "Opera"], "foreground": "Opera - GitHub"},
     h(("user", "Could you pull up Spotify for me?"), ("assistant", "Spotify is already open.")),
     "Spotify is already open.", "", "No, it's currently minimized right now, could you pull it up?", {"tool"},
     lambda r: "spotify" in r.lower()),
    ("search in browser", {"foreground": "Opera - Speed Dial", "open_apps": ["Opera", "Spotify"]},
     h(("user", "Open Opera GX"), ("assistant", "Opened Opera.")), "Opened Opera.", "",
     "Okay, I want you to search something interesting.", {"tool"}, None),
    ("misheard opera", {"foreground": "Opera GX - Speed Dial", "open_apps": ["Opera GX", "Spotify"]}, [], "", "",
     "Search something on the OpenRGX.", {"tool"}, lambda r: "opera" in r.lower()),
    ("misheard opera 2", {"open_apps": ["Opera GX", "Spotify (minimized)"], "foreground": "VS Code - brain.py"}, [], "", "",
     "No, pull up my Oprah Jicks.", {"tool"}, lambda r: "opera" in r.lower()),
    ("screen follow-up", {"foreground": "Opera - AstraStasis/Epsilon", "last_screen_look": {"minutes_ago": 1,
      "seen": "A GitHub page for the Epsilon repository by AstraStasis with files and commit history."}},
     h(("assistant", "The screenshot shows a GitHub page for the Epsilon repository.")),
     "The screenshot shows a GitHub page for the Epsilon repository.", "",
     "Anyway, um, could you describe the GitHub repository?", {"state", "tool"}, None),
    ("browser correction", {"foreground": "VS Code - run_epsilon.bat", "open_apps": ["VS Code", "Opera"]},
     h(("assistant", "The screen shows a code editor with run_epsilon.bat open.")),
     "The screen shows a code editor with run_epsilon.bat open.", "",
     "That's wrong. There's actually an active browser in the background at the moment.", {"chat", "tool", "state"}, None),
    ("stray letter", NOW, [], "", "", "D", {"ignore"}, None),
    ("fragment", NOW, h(("user", "What time is it?"), ("assistant", "It's 9:16.")), "It's 9:16.", "",
     "and what they use it.", {"ignore", "chat", "facts"}, None),  # facts asks "which do you mean?"
    ("music credit", NOW, [], "", "", "Who sang the song Lemon?", {"facts"}, None),
    ("favorite artist", NOW, [], "", "", "And who is my favorite artist? Did I say that?", {"memory"}, None),
    ("summary of earlier", NOW, [], "", "", "How could you summarize what we've talked about from earlier?", {"memory"}, None),
    ("open and play", NOW, [], "", "", "Open Spotify and play the music.", {"tool"}, None),
    ("new request after pending task", {"now": "Thursday 3 December 2026, 10:30 AM", "recent_actions": [
        {"action": "calendar_events", "ok": True, "result": "You have 2 events tomorrow: Rascal at 12 PM, Cinema at 6 PM."}]},
     h(("user", "change the cinema from 6pm to 12pm"), ("assistant", "Move Cinema from tomorrow at 6 PM to tomorrow at 12 PM? Say confirm.")),
     "Move Cinema from tomorrow at 6 PM to tomorrow at 12 PM? Say confirm.", "",
     "never mind that, play some music", {"tool"}, lambda r: "music" in r.lower() and "pause" not in r.lower()),
    ("feelings", NOW, [], "", "", "I'm so tired after that exam.", {"chat"}, None),
    ("advice", NOW, [], "", "", "Can you give me a life advice about imposter syndrome?", {"chat"}, None),
    ("holiday", NOW, [], "", "", "What was the occasion yesterday in the Philippines?", {"facts"}, None),
    ("hypocrite", NOW, [], "", "",
     "If I hate AI made videos and music but use AI to code for me, does that make me a hypocrite?", {"chat"}, None),
]


def main():
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    list(b._tokens([{"role": "user", "content": "hi"}], limit=1))
    selected = [c for c in CASES if len(sys.argv) < 2 or sys.argv[1].lower() in c[0].lower()]
    passed, times = 0, []
    for name, situation, history, said, offer, text, routes, check in selected:
        history = history + [{"role": "user", "content": text}]
        msgs = understanding.messages(text, history, situation, said, offer)
        started = time.monotonic()
        raw = "".join(b._tokens(msgs, limit=90, format=understanding.SCHEMA))
        times.append(time.monotonic() - started)
        result = understanding.parse(raw, text) or {}
        ok = result.get("route") in routes and (check is None or check(result.get("request", "")))
        passed += ok
        print(f"{'OK ' if ok else 'BAD'} {round(times[-1]*1000):5}ms {name:22} route={result.get('route'):6} "
              f"act={result.get('act'):10} request={result.get('request')!r}", flush=True)
    print(f"{passed}/{len(selected)} understood as intended; median {round(sorted(times)[len(times)//2]*1000)} ms")


if __name__ == "__main__":
    main()
