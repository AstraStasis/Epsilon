"""Local-model conversation checks. No microphone, playback, or desktop operations."""
import multiprocessing as mp
from pathlib import Path
import sys
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.group import Room


def main():
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.room, b.memory, b.pending_confirmation = Room(), None, None
    b.emit = lambda *args: None
    b._personal_facts = lambda: []
    # Keep private desktop observations and stored memories out of this synthetic test.
    b._situation = lambda: "It is Thursday 3 December 2026 on the user's PC."
    b.history = []
    spoken = []
    b.tts = SimpleNamespace(enqueue_sentence=spoken.append)
    state = {"pending_goal": "Search the browser", "pending_question": "Which topic?"}
    b.agent = SimpleNamespace(state=state, context=lambda: state, last_results=[])
    cases = [("How are you?", "chat"), ("Solar energy", "tool"),
             ("You keep opening the wrong browser", "chat"),
             ("No, I meant search for wind power", "tool")]
    correct = 0
    for text, expected in cases:
        b.history = [{"role": "user", "content": "Search something for me"},
                     {"role": "assistant", "content": "Which topic?"},
                     {"role": "user", "content": text}]
        got = b._route(text)
        correct += got == expected
        print(f"route {expected=} {got=} {text}", flush=True)
    state.clear()
    b.history = [{"role": "user", "content": "Introduce yourself briefly"}]
    reply = "".join(b._tokens(b._build_messages(), limit=100))
    print("introduction:", reply, flush=True)
    b.agent.last_results = [{"tool": "browser_search", "ok": False, "verified": False,
                            "message": "The browser connection is unavailable."}]
    b.history = [{"role": "user", "content": "Search for solar energy"}]
    b._reply_to_result("Search for solar energy", "The browser connection is unavailable.", 1)
    print("failure response:", " ".join(spoken), flush=True)
    print(f"{correct}/{len(cases)} contextual routes matched; inspect generated wording above.", flush=True)
    if correct != len(cases):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
