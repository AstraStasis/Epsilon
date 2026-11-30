"""Epsilon: local, interruptible voice assistant with low-resource standby."""
from pathlib import Path
import sys
import subprocess


def ensure_project_python():
    root = Path(__file__).resolve().parent
    environment = root / ".venv"
    if Path(sys.prefix).resolve() != environment.resolve():
        executable = "pythonw.exe" if Path(sys.executable).name.lower() == "pythonw.exe" else "python.exe"
        target = environment / "Scripts" / executable
        if target.is_file():
            # subprocess quotes Windows paths containing spaces; os.execv does not.
            raise SystemExit(subprocess.call([str(target), str(root / "main.py"), *sys.argv[1:]]))

if __name__ == "__main__":
    ensure_project_python()
    from epsilon.app import main
    main()
