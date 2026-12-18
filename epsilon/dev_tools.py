"""Read-only developer tools: git status, a diff summary, the project's tests and an excerpt of the open file.

The workspace is the folder open in the foreground VS Code window (its title names the folder; VS Code's own
storage.json maps that name to a path), else `dev_workspace` from epsilon.json. Nothing here writes to the
repository: no commit, push, reset, checkout, stash or clean. Tests run the project's own code, so they only
run when the user asks for them.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.parse import unquote, urlparse

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GIT_READ_ONLY = {"status", "diff", "log", "rev-parse", "ls-files", "branch"}
APP_SUFFIX = re.compile(r"\s+-\s+Visual Studio Code(?: - Insiders)?$")


# ---------------------------------------------------------------------------- workspace
def parse_vscode_title(title):
    """'● worker.py - Epsilon - Visual Studio Code' -> ('worker.py', 'Epsilon', dirty=True). None if not VS Code."""
    title = str(title or "").strip()
    if not APP_SUFFIX.search(title):
        return None
    dirty = title.startswith("●")
    parts = [p.strip() for p in APP_SUFFIX.sub("", title.lstrip("● ")).split(" - ")]
    parts = [re.sub(r"\s*\[(?:WSL|SSH|Dev Container|Codespaces)[^\]]*\]$", "", p) for p in parts if p]
    if not parts:
        return None
    folder = re.sub(r"\s*\(Workspace\)$", "", parts[-1])
    file = parts[0] if len(parts) > 1 else ""
    return file, folder, dirty


def _uri_path(uri):
    parsed = urlparse(str(uri))
    if parsed.scheme != "file":
        return None
    path = unquote(parsed.path)
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return Path(path)


def known_folders(appdata=None):
    """Folders VS Code has open or opened recently, newest first (from its storage.json)."""
    appdata = Path(appdata or os.environ.get("APPDATA", ""))
    found = []
    for product in ("Code", "Code - Insiders"):
        try:
            data = json.loads((appdata / product / "User" / "globalStorage" / "storage.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        state = data.get("windowsState") or {}
        uris = [(state.get("lastActiveWindow") or {}).get("folder")]
        uris += [w.get("folder") for w in state.get("openedWindows") or [] if isinstance(w, dict)]
        uris += [f.get("folderUri") for f in (data.get("backupWorkspaces") or {}).get("folders") or [] if isinstance(f, dict)]
        uris += list(((data.get("profileAssociations") or {}).get("workspaces") or {}).keys())
        for uri in uris:
            path = _uri_path(uri) if uri else None
            if path and path not in found:
                found.append(path)
    return found


def foreground_title():
    try:
        import win32gui
        return win32gui.GetWindowText(win32gui.GetForegroundWindow())
    except Exception:
        return ""


def find_vscode_title():
    """The foreground window if it is VS Code, else the most recent VS Code window."""
    title = foreground_title()
    if parse_vscode_title(title):
        return title
    try:
        import win32gui
        titles = []
        win32gui.EnumWindows(lambda h, _: titles.append(win32gui.GetWindowText(h)) if win32gui.IsWindowVisible(h) else None, None)
        return next((t for t in titles if parse_vscode_title(t)), "")
    except Exception:
        return ""


def resolve_workspace(project="", title=None, default="", folders=None):
    """Returns (root Path or None, active file name). project: a folder name or path the user said."""
    title = find_vscode_title() if title is None else title
    parsed = parse_vscode_title(title) or ("", "", False)
    file, folder_name = parsed[0], parsed[1]
    folders = known_folders() if folders is None else folders
    wanted = str(project or "").strip().strip("\"'")
    if wanted:
        direct = Path(wanted).expanduser()
        if direct.is_absolute() and direct.is_dir():
            return direct, ""
        key = re.sub(r"[^a-z0-9]", "", wanted.lower())
        match = next((f for f in folders if re.sub(r"[^a-z0-9]", "", f.name.lower()) == key), None)
        if match is None and default and re.sub(r"[^a-z0-9]", "", Path(default).name.lower()) == key:
            match = Path(default)
        return (match, "") if match is not None and match.is_dir() else (None, "")
    if folder_name:
        match = next((f for f in folders if f.name.lower() == folder_name.lower() and f.is_dir()), None)
        if match is not None:
            return match, file
    if default and Path(default).expanduser().is_dir():
        return Path(default).expanduser(), ""
    return None, ""


# ---------------------------------------------------------------------------- git (read-only)
def git(root, *args, timeout=15):
    if not args or args[0] not in GIT_READ_ONLY:
        raise PermissionError(f"git {args[0] if args else ''} is not a read-only command")
    exe = shutil.which("git")
    if not exe:
        raise FileNotFoundError("Git isn't installed or isn't on the PATH.")
    done = subprocess.run([exe, "-C", str(root), "--no-pager", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW,
                          env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout).strip()[:300] or f"git {args[0]} failed")
    return done.stdout


def summarize_status(porcelain):
    """git status --porcelain=v1 -b -> (spoken summary, data)."""
    lines = [line for line in porcelain.splitlines() if line.strip()]
    branch, ahead, behind = "", 0, 0
    if lines and lines[0].startswith("## "):
        head = lines.pop(0)[3:]
        branch = re.split(r"\.\.\.|\s", head, maxsplit=1)[0].replace("No commits yet on ", "")
        ahead = int((re.search(r"ahead (\d+)", head) or [0, 0])[1])
        behind = int((re.search(r"behind (\d+)", head) or [0, 0])[1])
    groups = {"modified": [], "added": [], "deleted": [], "renamed": [], "untracked": [], "conflicted": []}
    for line in lines:
        code, path = line[:2], line[3:].split(" -> ")[-1].strip('"')
        if code == "??":
            groups["untracked"].append(path)
        elif "U" in code or code in ("AA", "DD"):
            groups["conflicted"].append(path)
        elif "R" in code:
            groups["renamed"].append(path)
        elif "D" in code:
            groups["deleted"].append(path)
        elif "A" in code:
            groups["added"].append(path)
        else:
            groups["modified"].append(path)
    counts = [f"{len(v)} {k}" for k, v in groups.items() if v]
    where = f"On branch {branch}" if branch else "In this repository"
    sync = (f", {ahead} commit{'s' if ahead != 1 else ''} ahead" if ahead else "") + \
           (f", {behind} behind" if behind else "")
    if not counts:
        text = f"{where}{sync}. The working tree is clean."
    else:
        names = [Path(p).name for k in ("conflicted", "modified", "added", "deleted", "renamed", "untracked")
                 for p in groups[k]][:6]
        text = f"{where}{sync}: " + ", ".join(counts) + ". Including " + ", ".join(names) + "."
    return text, {"branch": branch, "ahead": ahead, "behind": behind, **groups}


def summarize_diff(numstat, untracked=0):
    rows = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            added, removed, path = parts
            rows.append((Path(path.split(" => ")[-1].strip("{}")).name, int(added) if added.isdigit() else 0,
                         int(removed) if removed.isdigit() else 0))
    if not rows:
        return ("No changes to tracked files since the last commit" + (f", but {untracked} new untracked "
                f"file{'s' if untracked != 1 else ''}." if untracked else "."), {"files": []})
    plus, minus = sum(r[1] for r in rows), sum(r[2] for r in rows)
    top = sorted(rows, key=lambda r: r[1] + r[2], reverse=True)[:3]
    text = (f"{len(rows)} file{'s' if len(rows) != 1 else ''} changed, {plus} lines added and {minus} removed. "
            "Most changed: " + ", ".join(f"{name} (+{a}, -{r})" for name, a, r in top) + ".")
    if untracked:
        text += f" Plus {untracked} untracked file{'s' if untracked != 1 else ''}."
    return text, {"files": [{"name": n, "added": a, "removed": r} for n, a, r in rows]}


# ---------------------------------------------------------------------------- tests
def test_command(root):
    """The project's own test runner, or None."""
    root = Path(root)
    python = next((str(p) for p in (root / ".venv" / "Scripts" / "python.exe", root / "venv" / "Scripts" / "python.exe",
                                    root / ".venv" / "bin" / "python") if p.is_file()), shutil.which("python") or "python")
    has_pytest = any((root / name).exists() for name in ("pytest.ini", "conftest.py", "tests/conftest.py")) or \
        "[tool.pytest" in _read(root / "pyproject.toml") or "[pytest]" in _read(root / "setup.cfg")
    if has_pytest:
        return [python, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"], "pytest"
    if (root / "tests").is_dir() and any((root / "tests").glob("test_*.py")):
        return [python, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"], "unittest"
    package = _read(root / "package.json")
    if package:
        try:
            script = json.loads(package).get("scripts", {}).get("test", "")
        except ValueError:
            script = ""
        if script and "no test specified" not in script:
            return [shutil.which("npm") or "npm", "test", "--silent"], "npm"
    if (root / "Cargo.toml").is_file():
        return [shutil.which("cargo") or "cargo", "test", "--quiet"], "cargo"
    if (root / "go.mod").is_file():
        return [shutil.which("go") or "go", "test", "./..."], "go"
    return None, ""


def _read(path, limit=200_000):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def summarize_tests(kind, output, code, seconds):
    """Spoken verdict from the runner's own summary line; failing test names, never tracebacks."""
    text = output[-20000:]
    failed_names = re.findall(r"^(?:FAIL|ERROR): (test\w*)", text, re.M)          # unittest
    failed_names += re.findall(r"^FAILED [^\s:]+::(?:\w+::)?(\w+)", text, re.M)   # pytest -q
    failed_names = list(dict.fromkeys(failed_names))
    took = f" in {seconds:.0f} seconds" if seconds >= 2 else ""
    if kind == "unittest":
        ran = re.search(r"Ran (\d+) tests?", text)
        total = int(ran[1]) if ran else None
        bad = re.search(r"FAILED \(([^)]*)\)", text)
        if code == 0 and total is not None:
            return f"All {total} tests passed{took}.", {"passed": total, "failed": 0}
        if bad:
            numbers = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", bad[1])}
            count = numbers.get("failures", 0) + numbers.get("errors", 0)
            return (f"{count} of {total} tests failed{took}" + (": " + ", ".join(failed_names[:5]) if failed_names else "")
                    + ".", {"passed": (total or 0) - count, "failed": count, "names": failed_names})
    if kind == "pytest":
        line = re.findall(r"(\d+) (passed|failed|errors?|skipped)", text)
        numbers = {}
        for value, label in line:
            numbers[label.rstrip("s") if label.startswith("error") else label] = int(value)
        failed = numbers.get("failed", 0) + numbers.get("error", 0)
        if numbers:
            if not failed and code == 0:
                return f"All {numbers.get('passed', 0)} tests passed{took}.", {"passed": numbers.get("passed", 0), "failed": 0}
            return (f"{failed} test{'s' if failed != 1 else ''} failed and {numbers.get('passed', 0)} passed{took}"
                    + (": " + ", ".join(failed_names[:5]) if failed_names else "") + ".",
                    {"passed": numbers.get("passed", 0), "failed": failed, "names": failed_names})
    if code == 0:
        return f"The {kind} tests passed{took}.", {"failed": 0}
    return f"The {kind} tests failed{took}. The details are in the log.", {"failed": None}


def _kill_tree(process):
    """npm/cargo start children of their own; stopping only the parent would leave them running."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=10,
                           creationflags=NO_WINDOW)
        else:
            process.kill()
    except Exception:
        process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def run_tests(root, should_stop=None, timeout=600):
    """Runs the project's tests; should_stop() is polled so a cancelled turn kills the run."""
    command, kind = test_command(root)
    if not command:
        return False, "I couldn't find a test suite in that project.", {}
    started = time.monotonic()
    process = subprocess.Popen(command, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                               creationflags=NO_WINDOW, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    chunks = []
    import threading
    reader = threading.Thread(target=lambda: chunks.append(process.stdout.read()), daemon=True)
    reader.start()
    try:
        while process.poll() is None:
            if should_stop and should_stop():
                raise InterruptedError
            if time.monotonic() - started > timeout:
                return False, f"The tests were still running after {timeout // 60} minutes, so I stopped them.", {}
            time.sleep(0.2)
    finally:
        if process.poll() is None:
            _kill_tree(process)
        reader.join(timeout=5)
        process.stdout.close()
    output = "".join(chunks)
    text, data = summarize_tests(kind, output, process.returncode, time.monotonic() - started)
    data.update(runner=kind, exit_code=process.returncode, tail=output[-1500:])
    return process.returncode == 0, text, data


# ---------------------------------------------------------------------------- active file
def find_file(root, name):
    """The open editor's file by name inside the workspace (most recently modified if several)."""
    if not name:
        return None
    skip = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", ".mypy_cache", ".ruff_cache"}
    found = []
    deadline = time.monotonic() + 2
    for path, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip]
        if name in files:
            found.append(Path(path) / name)
        if time.monotonic() > deadline:
            break
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def excerpt(path, root=None, max_lines=60):
    """Around the most recent uncommitted change when there is one (that's usually what the user means),
    else the top of the file. Returns (text with line numbers, first line, last line)."""
    lines = _read(path).splitlines()
    first = 1
    if root is not None:
        try:
            diff = git(root, "diff", "-U0", "--", str(path))
            hunks = [int(m) for m in re.findall(r"^@@ -\d+(?:,\d+)? \+(\d+)", diff, re.M)]
            if hunks:
                first = max(1, hunks[-1] - max_lines // 3)
        except Exception:
            pass
    chosen = lines[first - 1:first - 1 + max_lines]
    numbered = "\n".join(f"{first + i}: {line[:200]}" for i, line in enumerate(chosen))
    return numbered[:6000], first, first + len(chosen) - 1
