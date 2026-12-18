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
    parser.add_argument("--enroll-voice", action="store_true", help="record a few phrases so Epsilon knows your voice")
    parser.add_argument("--verify-voice", action="store_true", help="check voice ID: owner or guest?")
    parser.add_argument("--pair", action="store_true", help="set up the phone bridge over Tailscale and show a QR code")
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
    if args.enroll_voice or args.verify_voice:
        from . import speaker_id
        raise SystemExit(speaker_id.enroll_cli(config) if args.enroll_voice else speaker_id.verify_cli(config))
    if args.pair:
        from . import bridge
        raise SystemExit(bridge.pair_cli(config))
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
                                              "ollama", "mss", "PIL", "soundcard", "googleapiclient", "fastapi",
                                              "uvicorn", "segno")}}
        from . import google_apps
        info["google_connected"] = google_apps.connected()
        from .speaker_id import MODEL_PATH as VOICE_MODEL, OWNER_PATH
        from .turn import MODEL_PATH as TURN_MODEL
        info["smart_turn_model_present"] = TURN_MODEL.is_file()
        info["voice_id_model_present"] = VOICE_MODEL.is_file()
        info["voice_enrolled"] = OWNER_PATH.is_file()
        from .bridge import TOKEN_FILE, tailscale_exe
        from .smart_home import CONFIG_PATH as HOME_CONFIG
        info["bridge_token_created"] = TOKEN_FILE.is_file()
        info["tailscale_installed"] = tailscale_exe() is not None
        info["smart_home_configured"] = HOME_CONFIG.is_file()
        from .runtime import hotkey_available
        info["hotkeys_free_now"] = {  # False while Epsilon itself is running (it holds its own hotkey)
            f"Ctrl+Alt+{key}": hotkey_available(key)
            for key in dict.fromkeys(k for k in (config.wake_hotkey_key, config.wake_hotkey_fallback) if k)}
        from . import notes
        roots = notes.folders(config)
        if roots:
            import sqlite3
            notes_info = {"folders_found": [str(p) for p in roots if p.is_dir()],
                          "folders_missing": [str(p) for p in roots if not p.is_dir()],
                          "pdf_reader": importlib.util.find_spec("pypdf") is not None, "indexing_now": notes.busy()}
            if notes.DB.exists():
                connection = sqlite3.connect(str(notes.DB))
                try:
                    notes_info.update(notes.status(connection))
                finally:
                    connection.close()
            info["notes"] = notes_info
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
        ui.run_ui(None, preview=True, seconds=args.seconds,
                  orb_size=config.orb_size, orb_corner=config.orb_corner)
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
        ui.run_ui(runtime, seconds=args.seconds,
                  orb_size=config.orb_size, orb_corner=config.orb_corner)
    finally:
        runtime.close()
        instance.close()
    if runtime.restart_requested:
        restart()


def restart():
    """Tray 'Restart Epsilon': a fresh copy in the background once this one has released the mic and the lock."""
    import subprocess
    import sys
    logging.info("Restarting Epsilon")
    subprocess.Popen([sys.executable, str(ROOT / "main.py")], cwd=str(ROOT),
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), close_fds=True)

