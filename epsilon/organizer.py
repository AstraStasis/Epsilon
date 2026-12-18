"""Phase 15: Smart Downloads & Desktop Organizer with spoken preview and full undo."""
from collections import Counter
import json
from pathlib import Path
import shutil
import time
from .core import ROOT

UNDO_FILE = ROOT / "organizer_undo.json"
CATEGORIES = {
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".odt", ".epub"},
    "Spreadsheets": {".xlsx", ".xls", ".csv", ".tsv", ".ods"},
    "Presentations": {".pptx", ".ppt", ".odp"},
    "Images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".heic"},
    "Audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".wma"},
    "Video": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz", ".xz"},
    "Installers": {".exe", ".msi", ".msix", ".iso"},
    "Code": {".py", ".js", ".ts", ".html", ".css", ".json", ".yaml", ".yml", ".c", ".cpp", ".h", ".java", ".cs", ".go", ".rs", ".sql", ".sh"},
}
SUFFIX_TO_CATEGORY = {ext: cat for cat, exts in CATEGORIES.items() for ext in exts}
SKIP_SUFFIXES = {".lnk", ".url", ".ini", ".tmp", ".crdownload", ".part"}


def plan_organization(folder):
    """Inspect top-level files in folder and return a non-destructive move plan."""
    root = Path(folder).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "error": f"Folder not found: {root}", "folder": str(root), "moves": [], "counts": {}}
    moves = []
    counts = Counter()
    for item in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not item.is_file() or item.name.startswith("."):
            continue
        suffix = item.suffix.lower()
        if suffix in SKIP_SUFFIXES:
            continue
        category = SUFFIX_TO_CATEGORY.get(suffix)
        if not category:
            continue
        dest = root / category / item.name
        moves.append({"src": str(item), "dst": str(dest), "category": category})
        counts[category] += 1
    return {"ok": True, "folder": str(root), "moves": moves, "counts": dict(counts)}


def preview_text(plan):
    """Short spoken preview of what will be moved before asking for confirmation."""
    if not plan.get("ok"):
        return plan.get("error", "I couldn't inspect that folder.")
    moves = plan.get("moves", [])
    if not moves:
        return f"{Path(plan['folder']).name} already looks tidy — nothing to sort."
    parts = [f"{n} into {cat}" for cat, n in sorted(plan["counts"].items(), key=lambda kv: (-kv[1], kv[0]))]
    summary = ", ".join(parts[:5])
    return f"I can organize {len(moves)} file{'s' if len(moves) != 1 else ''} in {Path(plan['folder']).name}: {summary}. Say confirm to proceed."


def _unique_dest(path):
    target = Path(path)
    if not target.exists():
        return target
    stem, ext = target.stem, target.suffix
    for i in range(1, 1000):
        cand = target.with_name(f"{stem}_{i}{ext}")
        if not cand.exists():
            return cand
    return target.with_name(f"{stem}_{int(time.time())}{ext}")


def apply_plan(plan, undo_path=UNDO_FILE):
    """Execute a move plan safely and persist a rollback manifest."""
    if not plan.get("ok") or not plan.get("moves"):
        return False, "Nothing to organize."
    root = Path(plan["folder"]).resolve()
    completed = []
    for step in plan["moves"]:
        src = Path(step["src"]).resolve()
        if not src.is_file() or not src.is_relative_to(root):
            continue
        dst = _unique_dest(Path(step["dst"]))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        completed.append({"src": str(src), "dst": str(dst)})
    if not completed:
        return False, "No files were moved."
    manifest = {"folder": str(root), "at": time.time(), "moves": completed}
    Path(undo_path).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return True, f"Organized {len(completed)} file{'s' if len(completed) != 1 else ''} in {root.name}. Say undo if you want them put back."


def undo_last(undo_path=UNDO_FILE):
    """Restore files from the most recent apply_plan() manifest."""
    path = Path(undo_path)
    if not path.is_file():
        return False, "There is no recent folder organization to undo."
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "The undo record couldn't be read."
    restored = 0
    touched_dirs = set()
    for step in reversed(manifest.get("moves", [])):
        src, dst = Path(step["src"]), Path(step["dst"])
        if dst.is_file():
            target = _unique_dest(src) if src.exists() else src
            shutil.move(str(dst), str(target))
            touched_dirs.add(dst.parent)
            restored += 1
    for folder in touched_dirs:
        try:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass
    path.unlink(missing_ok=True)
    return restored > 0, f"Restored {restored} file{'s' if restored != 1 else ''} back to their original spot."
