"""Install lightweight additions and the public Vosk wake model into this workspace."""
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent


def main():
    uv = shutil.which("uv")
    command = [uv, "pip", "install", "--python", sys.executable] if uv else [sys.executable, "-m", "pip", "install"]
    subprocess.run(command + ["vosk==0.3.45", "webrtcvad-wheels==2.0.14.post1"], check=True)
    models = ROOT / "models"
    models.mkdir(exist_ok=True)
    target = models / "vosk-model-small-en-us-0.15"
    if not target.is_dir():
        archive = models / "wake-model.zip"
        urllib.request.urlretrieve("https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip", archive)
        with zipfile.ZipFile(archive) as source:
            for member in source.infolist():
                resolved = (models / member.filename).resolve()
                if not resolved.is_relative_to(models.resolve()):
                    raise ValueError("Unsafe path in wake model archive")
            source.extractall(models)
    print("Wake listener installed. Run main.py --diagnose to check the existing speech stack.")


if __name__ == "__main__":
    main()
