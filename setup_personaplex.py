"""Download gated weights explicitly; never download multi-GB models on wake."""
import argparse
import json
from pathlib import Path
import shutil
import tarfile
from epsilon.core import Settings
from epsilon.personaplex import FILES, REPO, model_directory, preflight


def extract_voices(archive, target):
    with tarfile.open(archive, "r:gz") as tar:
        # Extract only regular preset files. Never follow links or archive paths.
        for member in tar.getmembers():
            name = Path(member.name).name
            if member.isfile() and name.endswith(".pt") and name.startswith(("NATF", "NATM", "VARF", "VARM")):
                target.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as source, (target / name).open("wb") as output:
                    shutil.copyfileobj(source, output)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--enable", action="store_true", help="Enable only after assets and resource checks pass")
    args = parser.parse_args()
    config = Settings.load()
    folder = model_directory(config)
    if args.download:
        from huggingface_hub import snapshot_download
        folder.mkdir(parents=True, exist_ok=True)
        snapshot_download(REPO, local_dir=str(folder), allow_patterns=[*FILES, "voices.tgz", "config.json"], max_workers=2)
        extract_voices(folder / "voices.tgz", folder / "voices")
    problem = preflight(config)
    print(problem or f"Assets and RAM check passed. Female voice: {config.personaplex_voice}. Live speed is not yet validated.")
    if args.enable:
        if problem:
            raise SystemExit("Not enabled; resolve the preflight issue first.")
        from epsilon.core import ROOT
        path = ROOT / "epsilon.json"
        data = json.loads(path.read_text())
        data.update(voice_backend="personaplex", personaplex_voice=config.personaplex_voice)
        from epsilon.storage import write_json
        write_json(path, data)
        print("PersonaPlex selected. Restart Epsilon to apply; classic mode remains available via --backend classic.")


if __name__ == "__main__":
    main()
