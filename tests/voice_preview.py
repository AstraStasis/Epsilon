"""Play (and save) a sample of the configured voice:
    .venv\\Scripts\\python.exe tests\\voice_preview.py [pocket|piper|kokoro] [voice_or_wav] [--silent] [--quantize]
"""
import sys
import time
from pathlib import Path
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from epsilon.core import ROOT, Settings  # noqa: E402
from epsilon import speech  # noqa: E402

LINE = ("Good evening, sir. All systems are online. I've opened a new document "
        "and the essay is underway. Shall I render the final draft?")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    config = Settings.load()
    if len(args) > 0:
        config.tts_backend = args[0]
    if len(args) > 1:
        if config.tts_backend == "pocket":
            config.pocket_voice = args[1]
        elif config.tts_backend == "piper":
            config.piper_model = args[1]
        else:
            config.voice = args[1]
    if "--quantize" in flags:
        config.pocket_quantize = True

    loaders = {"piper": speech._load_piper, "pocket": speech._load_pocket, "kokoro": speech._load_kokoro}
    load = loaders[config.tts_backend]
    t_load = time.monotonic()
    synthesize, rate = load(config)
    load_s = time.monotonic() - t_load

    started = time.monotonic()
    first_chunk_s = None
    chunks = []
    for chunk in synthesize(LINE):
        if first_chunk_s is None:
            first_chunk_s = time.monotonic() - started
        chunks.append(chunk)
    audio = np.concatenate(chunks)
    elapsed = time.monotonic() - started
    duration = len(audio) / rate

    if config.tts_backend == "piper":
        name = "piper-jarvis"
    elif config.tts_backend == "pocket":
        name = "pocket-" + Path(config.pocket_voice).stem
    else:
        name = f"kokoro-{config.voice}"
    out = ROOT / "logs" / f"voice-{name}.wav"
    import soundfile
    soundfile.write(out, audio, rate)
    print(f"{name}: loaded in {load_s:.2f}s | first chunk {first_chunk_s*1000:.0f}ms | "
          f"{duration:.1f}s audio in {elapsed:.2f}s ({duration/elapsed:.2f}x realtime) -> {out}")
    if "--silent" not in flags:
        import sounddevice as sd
        sd.play(audio, rate)
        sd.wait()


if __name__ == "__main__":
    main()
