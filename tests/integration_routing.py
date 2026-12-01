"""Real-model routing check: tool (desktop/personal data) vs facts (checked) vs chat. No actions run.

Run:  .venv\\Scripts\\python.exe tests\\integration_routing.py
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import multiprocessing as mp
import time
from epsilon.brain import Brain
from epsilon.core import Settings
from epsilon.group import Room

CASES = {
    "chat": ["how are you doing today", "I'm so tired after that exam", "thanks, that was really helpful",
             "tell me a joke", "should I learn rust or go", "I love this song", "what do you think about rainy days",
             "you're getting better at this", "I got a new haircut and it was nice", "introduce yourself",
             "can you explain how rain forms", "what can you do"],
    "tool": ["my eyes are killing me from this glare", "it's way too quiet in here", "did anyone get back to me",
             "what have I got going on later", "can you put that in a document", "open spotify and play some music",
             "what does this error mean", "how much battery have I got left", "save it as notes.txt",
             "check my email for the converge bill", "let my boss know I'll be late", "make it a bit bigger"],
    "facts": ["who sang the song Lemon", "what's Ado's most famous song", "who directed Parasite",
              "is today a holiday", "how tall is Mount Everest", "when did the Berlin wall fall",
              "who voices Sakuta in Rascal Does Not Dream", "name one of her famous songs",
              "what's the capital of Australia", "who won the last world cup", "is it true that goldfish have a three second memory",
              "what year did Ado debut"],
}


def main():
    b = Brain.__new__(Brain)
    b.config = Settings.load()
    b.model = b.config.model
    b.epoch, b.turn = mp.Value("i", 1), 1
    b.emit = lambda *a: None
    b.room = Room()
    list(b._tokens([{"role": "user", "content": "hi"}], limit=1))  # warm the model
    correct, total, times = 0, 0, []
    for expected, phrases in CASES.items():
        for text in phrases:
            b.history = ([{"role": "user", "content": "Do you know Ado?"},
                          {"role": "assistant", "content": "Ado is a Japanese singer who debuted with Usseewa."}]
                         if "her" in text else []) + [{"role": "user", "content": text}]
            started = time.monotonic()
            got = b._route(text)
            times.append(time.monotonic() - started)
            total += 1
            correct += got == expected
            print(f"{'OK ' if got == expected else 'BAD'} want={expected:5} got={got:5} {round(times[-1]*1000):4}ms  {text}")
    print(f"{correct}/{total} routed as intended; median {round(sorted(times)[len(times)//2]*1000)} ms")


if __name__ == "__main__":
    main()
