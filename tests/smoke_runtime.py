"""Real local-model smoke test. Plays speech, no desktop actions or microphone recording."""
import json
import logging
from pathlib import Path
import sys
import time
import urllib.request
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from epsilon.core import ROOT, Settings, advance, current, begin_capture
from epsilon.runtime import Supervisor


def wait_for(predicate, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError("Timed out waiting for runtime condition")


def main():
    logging.basicConfig(level=logging.INFO)
    config = Settings.load()
    if len(sys.argv) > 1:
        config.model = sys.argv[1]
    config.idle_seconds = 0
    runtime = Supervisor(config)
    results = {}
    history = ROOT / "conversation.json"
    original = history.read_bytes() if history.exists() else None
    context = ROOT / "task_context.json"
    original_context = context.read_bytes() if context.exists() else None
    try:
        runtime.start(microphone=False, hotkeys=False)
        wait_for(lambda: runtime._wake_recognizer is not None)
        parent = psutil.Process()
        results["standby_rss_mb"] = round(parent.memory_info().rss / 1024**2, 1)
        results["standby_heavy_imports"] = [name for name in ("torch", "kokoro", "faster_whisper") if name in sys.modules]
        assert not results["standby_heavy_imports"]
        start = time.monotonic()
        runtime.wake()
        wait_for(lambda: runtime.mode == "awake", 150)
        results["wake_seconds"] = round(time.monotonic()-start, 2)
        child = psutil.Process(runtime.process.pid)
        results["awake_worker_rss_mb"] = round(child.memory_info().rss / 1024**2, 1)
        runtime.submit("Explain how rain forms in two short sentences.")
        wait_for(lambda: any(k == "speaking" and t == 2 and value for k, t, value in runtime.history), 100)
        old_turn = current(runtime.epoch)
        candidate = begin_capture(runtime.capture_id, runtime.playback_paused)
        runtime.commands.put(("audio", candidate, bytes(32000)))
        wait_for(lambda: any(k == "metric" and isinstance(v, dict) and
                             v.get("rejected_audio") == candidate and v.get("reply_preserved")
                             for k, t, v in runtime.history), 20)
        assert current(runtime.epoch) == old_turn
        assert not runtime.playback_paused.is_set()
        results["empty_recognition_preserves_reply"] = True
        start = time.monotonic()
        runtime.submit("stop")
        wait_for(lambda: current(runtime.epoch) != old_turn)
        wait_for(lambda: any(k == "speaking" and t == old_turn and not v for k, t, v in runtime.history), 10)
        results["interrupt_observed_ms"] = round((time.monotonic()-start)*1000)
        time.sleep(0.5)
        runtime.submit("What time is it?")
        new_turn = old_turn + 2
        wait_for(lambda: any(k == "tool_result" and t == new_turn and isinstance(v, dict)
                            and v.get("tool") == "get_time" and v.get("ok")
                            for k, t, v in runtime.history), 30)
        wait_for(lambda: any(k == "speaking" and t == new_turn and v for k, t, v in runtime.history), 30)
        wait_for(lambda: any(k == "busy" and t == new_turn and not v for k, t, v in runtime.history), 30)
        start = time.monotonic()
        runtime.standby()
        wait_for(lambda: runtime.mode == "standby", 30)
        results["standby_release_seconds"] = round(time.monotonic()-start, 2)
        assert runtime.process is None
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=5) as response:
            running = json.load(response)["models"]
        results["ollama_models_after_standby"] = [m["name"] for m in running]
        assert config.model not in results["ollama_models_after_standby"]
        runtime.config.idle_seconds = 2
        start = time.monotonic()
        runtime.wake()
        wait_for(lambda: runtime.mode == "awake", 120)
        results["second_wake_seconds"] = round(time.monotonic()-start, 2)
        wait_for(lambda: runtime.mode == "standby", 45)
        results["automatic_standby_passed"] = runtime.process is None
        assert results["automatic_standby_passed"]
        errors = [v for k, t, v in runtime.history if k in ("error", "fatal")]
        results["errors"] = errors
        assert not errors, errors
    finally:
        runtime.close()
        if original is not None:
            history.write_bytes(original)
        elif history.exists():
            history.unlink()
        if original_context is not None:
            context.write_bytes(original_context)
        elif context.exists():
            context.unlink()
        (ROOT / "logs").mkdir(exist_ok=True)
        (ROOT / "logs/smoke-results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
