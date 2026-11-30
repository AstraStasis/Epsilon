"""Launch and diagnostics for Epsilon."""
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import multiprocessing
import socket
import sys
import os
from .core import ROOT, Settings


def configure_logging():
    folder = ROOT / "logs"
    folder.mkdir(exist_ok=True)
    handlers = [RotatingFileHandler(folder / "epsilon.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")]
    if sys.stdout:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def clap_test(config, seconds=30):
    """Calibrate double-clap wake with the real microphone: shows loud transients and detections."""
    import queue
    import time
    import sounddevice as sd
    from .clap import ClapDetector
    detector = ClapDetector(min_peak=config.clap_min_peak)
    frames = queue.Queue()
    print(f"Clap twice (about half a second apart) a few times, and also talk normally. "
          f"Listening for {seconds} s; clap_min_peak = {config.clap_min_peak}.")
    with sd.RawInputStream(samplerate=16000, blocksize=480, dtype="int16", channels=1,
                           device=config.input_device, callback=lambda data, *_: frames.put(bytes(data))):
        end = time.monotonic() + seconds
        loudest = 0.0
        while time.monotonic() < end:
            try:
                frame = frames.get(timeout=0.5)
            except queue.Empty:
                continue
            if detector.feed(frame):
                print("  DOUBLE CLAP DETECTED")
            stats = detector.last
            if stats and stats.get("peak", 0) >= max(0.03, loudest * 0.6):
                loudest = max(loudest, stats["peak"])
                print(f"  transient peak={stats['peak']} brightness={stats['brightness']} floor={stats['floor']}")
    print("If claps are missed, lower clap_min_peak in epsilon.json (claps must also show brightness >= 0.35). "
          "If noises trigger it, raise clap_min_peak or set clap_wake to false.")


def main():
    multiprocessing.freeze_support()
    os.environ["SDL_DISABLE_IME"] = "1"
    parser = argparse.ArgumentParser(description="Epsilon local voice assistant")
    parser.add_argument("--preview-ui", action="store_true")
    parser.add_argument("--state", default="idle")
    parser.add_argument("--seconds", type=float)
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--support-trace", action="store_true", help="print timing and outcome events with private text omitted")
    parser.add_argument("--awake", action="store_true")
    parser.add_argument("--backend", choices=("classic", "personaplex"))
    parser.add_argument("--personaplex-check", action="store_true")
    parser.add_argument("--clap-test", action="store_true", help="print double-clap detections for 30 seconds")
    args = parser.parse_args()
    configure_logging()
    if args.support_trace:
        import ast
        import re
        with (ROOT / "logs" / "epsilon.log").open(encoding="utf-8", errors="replace") as log:
            session = None
            for line in log:
                marker = re.search(r" INFO session=([0-9a-f]{12}) build=([0-9a-f]{12}) config=([0-9a-f]{12})$", line)
                if marker:
                    session = marker[1]
                    print(json.dumps(dict(session=session, build=marker[2], config=marker[3])))
                    continue
                match = re.match(r"^([\d:, .-]+) INFO (metric|tool_result) turn=(\d+) (.*)$", line)
                if not match:
                    continue
                try:
                    data = ast.literal_eval(match[4])
                except (ValueError, SyntaxError):
                    continue
                if not isinstance(data, dict):
                    continue
                allowed = {"transcription_ms", "audio_ms", "first_token_ms", "tts_loaded_ms", "end_of_speech_to_first_audio_ms",
                           "tts_synthesis_ms", "ok", "verified", "cancelled", "recognized"}
                fields = {k: v for k, v in data.items() if k in allowed and type(v) in (float, int, bool)}
                if fields:
                    print(json.dumps(dict(session=session, time=match[1].strip(), turn=int(match[3]), event=match[2], **fields)))
        return
    if args.list_devices:
        import sounddevice
        print(sounddevice.query_devices())
        return
    config = Settings.load()
    if args.clap_test:
        clap_test(config)
        return
    if args.backend:
        config.voice_backend = args.backend
    if args.personaplex_check:
        from .personaplex import preflight
        problem = preflight(config)
        print(problem or "PersonaPlex assets and RAM checks passed; live performance still needs testing.")
        return
    if args.diagnose:
        import importlib.util
        import urllib.request
        import psutil
        info = {"ram_gb": round(psutil.virtual_memory().total / 1024**3, 1),
                "wake_model_present": (ROOT / config.wake_model).is_dir(),
                "settings": config.dict(),
                "dependencies": {name: importlib.util.find_spec(name) is not None
                                 for name in ("vosk", "onnxruntime", "kokoro", "piper", "pocket_tts", "faster_whisper",
                                              "ollama", "mss", "PIL", "soundcard", "googleapiclient")}}
        from . import google_apps
        info["google_connected"] = google_apps.connected()
        try:
            with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as response:
                info["installed_models"] = [m["name"] for m in json.load(response)["models"]]
        except Exception as exc:
            info["ollama_error"] = str(exc)
        if "installed_models" in info:
            info["vision_model_installed"] = config.vision_model in info["installed_models"]
        print(json.dumps(info, indent=2))
        return
    from . import ui
    if args.preview_ui:
        ui.set_state(args.state)
        ui.run_ui(None, preview=True, seconds=args.seconds)
        return
    from .runtime import Supervisor
    # Holding the port for the process lifetime prevents competing microphone listeners.
    instance = socket.socket()
    try:
        instance.bind(("127.0.0.1", 47863))
    except OSError:
        logging.error("Epsilon is already running. Ctrl+Alt+Space toggles wake/standby.")
        instance.close()
        return
    import hashlib
    import uuid
    build = hashlib.sha256()
    for module in sorted((ROOT / "epsilon").glob("*.py")):
        build.update(module.read_bytes())
    fingerprint = hashlib.sha256(json.dumps(config.dict(), sort_keys=True).encode()).hexdigest()[:12]
    logging.info("session=%s build=%s config=%s", uuid.uuid4().hex[:12], build.hexdigest()[:12], fingerprint)
    runtime = Supervisor(config, ui)
    try:
        runtime.start()
        if args.awake or config.start_awake:
            runtime.wake()
        ui.run_ui(runtime, seconds=args.seconds)
    finally:
        runtime.close()
        instance.close()

