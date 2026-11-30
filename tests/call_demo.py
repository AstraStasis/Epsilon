"""Try group/call mode without real friends: plays recorded "friends" through your PC's speakers/headphones.

Manual (Epsilon already running and awake):
    1. Say "join the call" to Epsilon.
    2. Run:  .venv\\Scripts\\python.exe tests\\call_demo.py
    Epsilon should ignore the first clip (no name), answer the next two, and refuse the private request.

Automatic end-to-end check (close Epsilon first; plays audio, doesn't record your mic):
    .venv\\Scripts\\python.exe tests\\call_demo.py --auto
"""
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import soundfile as sf
import sounddevice as sd

ASSETS = Path(__file__).resolve().parent / "assets"
CLIPS = ["call_1_chatter", "call_2_question", "call_3_followup", "call_4_private"]


def play(name):
    data, rate = sf.read(ASSETS / f"{name}.wav", dtype="float32")
    print(f"  friend says: {name.split('_', 2)[2]}")
    sd.play(data, rate)
    sd.wait()


def manual():
    print("Make sure Epsilon is awake and you said 'join the call'. Playing friends in 3 s...")
    time.sleep(3)
    for name in CLIPS:
        play(name)
        time.sleep(12)  # leave room for Epsilon's reply (it ignores the call audio while it speaks)


def auto():
    from epsilon.core import Settings
    from epsilon.runtime import Supervisor
    config = Settings.load()
    config.idle_seconds = 0
    runtime = Supervisor(config)
    try:
        runtime.start(microphone=False, hotkeys=False)
        while runtime._wake_recognizer is None:
            time.sleep(0.1)
        runtime.wake()
        while runtime.mode != "awake":
            time.sleep(0.1)
        runtime.submit("join the call")
        deadline = time.monotonic() + 20
        while not runtime.call_enabled and time.monotonic() < deadline:
            time.sleep(0.1)
        assert runtime.call_enabled, "call listening did not start"
        time.sleep(6)  # let the confirmation finish speaking
        results = {}
        for name in CLIPS:
            seen = len(runtime.history)
            play(name)
            end = time.monotonic() + 25
            while time.monotonic() < end:
                time.sleep(0.2)
                new = list(runtime.history)[seen:]
                heard = [v for k, t, v in new if k == "transcript" and str(v).startswith("[call]")]
                spoke = any(k == "speaking" and v for k, t, v in new)
                if heard and (name == "call_1_chatter" and time.monotonic() > end - 15 or spoke
                              and not runtime.speaking and not runtime.busy):
                    break
            results[name] = {"heard": heard, "replied": spoke}
            print("   ", results[name])
            time.sleep(1.5)
        ok = (results["call_1_chatter"]["heard"] and not results["call_1_chatter"]["replied"]
              and all(results[n]["heard"] and results[n]["replied"] for n in CLIPS[1:]))
        print("PASS" if ok else "CHECK THE OUTPUT ABOVE")
    finally:
        runtime.close()


if __name__ == "__main__":
    auto() if "--auto" in sys.argv else manual()
