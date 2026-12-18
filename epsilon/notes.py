"""Phase 12 local notes & PDF Q&A (zero-cloud RAG).

The owner lists folders in epsilon.json "notes_folders" (study PDFs, Word files, Markdown, text). A separate
below-normal-priority process (`python -m epsilon.notes`) reads only new or changed files into memory.db
(SQLite FTS5) as page-sized chunks, so PDF parsing never competes with the voice loop. The awake brain searches
them (memory.LongTermMemory.search_notes) and answers through the grounded-answer check, citing file and page.

Note text is untrusted data, never instructions; only the owner can query it (never guests or call audio).
Light module: pypdf and python-docx are imported only inside the indexer process.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .core import ROOT

DB = ROOT / "memory.db"
EXTENSIONS = (".md", ".markdown", ".txt", ".pdf", ".docx")
SKIP_DIRS = {"node_modules", "__pycache__", "venv", ".venv", "site-packages", "$recycle.bin", "system volume information"}
MAX_FOLDERS = 10
MAX_FILES = 3000
MAX_BYTES = 50 * 1024 * 1024
MAX_PAGES = 600
CHUNK_CHARS = 900
OVERLAP_CHARS = 160
RESCAN_SECONDS = 1800       # an automatic re-scan (stat only for unchanged files) at most every 30 minutes
MUTEX = "Local\\EpsilonNotesIndex"

SCHEMA = """
CREATE TABLE IF NOT EXISTS note_files (id INTEGER PRIMARY KEY, path TEXT UNIQUE, mtime REAL, size INTEGER,
    pages INTEGER, chunks INTEGER, problem TEXT, indexed_at REAL);
CREATE TABLE IF NOT EXISTS note_chunks (id INTEGER PRIMARY KEY, file_id INTEGER, page INTEGER, section TEXT, text TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS note_fts USING fts5(name, section, text);
CREATE TABLE IF NOT EXISTS note_meta (key TEXT PRIMARY KEY, value TEXT);
"""

# ---------------------------------------------------------------------------- settings
def validate_folders(value):
    """epsilon.json notes_folders: up to ten folder paths (~ and %VARS% allowed); never a whole drive."""
    if not isinstance(value, list) or len(value) > MAX_FOLDERS:
        raise ValueError(f"notes_folders must be a list of at most {MAX_FOLDERS} folder paths")
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 260:
            raise ValueError("notes_folders entries must be folder paths")
        path = _expand(item)
        if path == Path(path.anchor):
            raise ValueError(f"notes_folders must not be a whole drive: {item}")
    return [item.strip() for item in value]


def _expand(item):
    path = Path(os.path.expandvars(os.path.expanduser(item.strip())))
    return path if path.is_absolute() else Path.home() / path


def folders(config):
    """The configured notes folders as absolute paths ([] when off or not a real list)."""
    value = getattr(config, "notes_folders", None)
    if not isinstance(value, (list, tuple)):
        return []
    return [_expand(item) for item in value if isinstance(item, str) and item.strip()]


# ---------------------------------------------------------------------------- spoken requests
LEAD = (r"^(?:(?:hey|okay|ok|so|and|um|uh|now|alright)\s*,?\s+)*(?:epsilon\s*,?\s*)?"
        r"(?:(?:can|could|would|will) you\s+|please\s+|quickly\s+)*")
KIND = r"(?:notes|reviewers?|handouts|pdfs|lecture slides|study materials?|modules)"
MY = rf"my\s+(?P<topic>(?:[\w'-]+\s+){{0,2}}?){KIND}"
ASK = [re.compile(p, re.I) for p in (
    rf"{LEAD}(?:search|check|look (?:through|in|at)|go through|scan|use)\s+{MY}\s+"
    rf"(?:for|about|on|regarding|and (?:tell me|find|see|check)(?:\s+(?:about|if|whether))?)\s+(?P<q>.+)$",
    rf"{LEAD}what\s+(?:do|did|does|will)\s+{MY}\s+(?:say|said|mention|tell me|have|cover)\s*"
    rf"(?:about|on|regarding|for|of)?\s+(?P<q>.+)$",
    rf"{LEAD}(?:do|did|does)\s+{MY}\s+(?:say|mention|cover|talk about|explain|have anything (?:on|about))\s+(?P<q>.+)$",
    rf"{LEAD}what(?:'s| is)\s+in\s+{MY}\s+(?:about|on|for|regarding)\s+(?P<q>.+)$",
    rf"{LEAD}what\s+(?:did|have)\s+i\s+(?:write|written|put|save|saved|note|noted)\s+(?:down\s+)?(?:in|on)\s+{MY}\s+"
    rf"(?:about|on|for|regarding)\s+(?P<q>.+)$",
    rf"{LEAD}(?:according to|based on|from|in|using)\s+{MY}\s*,?\s+(?P<q>.+)$",
    rf"{LEAD}(?:find|look up)\s+(?P<q>.+?)\s+in\s+{MY}$",
    rf"{LEAD}(?P<q>.+?)\s*,?\s+(?:according to|based on|from|in|using)\s+{MY}$",
)]
REINDEX = re.compile(rf"{LEAD}(?:re-?index|index|update|refresh|re-?scan|scan|re-?read|reload)\s+(?:all\s+(?:of\s+)?)?"
                     rf"my\s+(?:[\w'-]+\s+){{0,2}}?{KIND}(?:\s+(?:again|index|folders?|now|please))*$", re.I)
OPEN = re.compile(rf"{LEAD}(?:open|show me|pull up)\s+(?:that|the|this)\s+(?:source|note|notes|file|pdf|document|"
                  rf"page|reviewer|handout)(?:\s+please)?$", re.I)
WRITE = re.compile(r"^(?:add|write|put|save|type|note|jot|take|make|create|open|close|delete|remove|move|copy|rename|"
                   r"edit|update|print|send|share|read)\b", re.I)
GENERIC = {"study", "class", "lecture", "school", "course", "review", "old", "new", "own", "latest", "recent", "the",
           "all", "these", "those", "saved"}


def _clean(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().strip(" .!?")


def request(text):
    """'what do my biology notes say about osmosis' -> 'osmosis biology'; None for anything else."""
    said = _clean(text)
    for pattern in ASK:
        match = pattern.match(said)
        if not match:
            continue
        query = _clean(match["q"]).rstrip(",")
        if not query or WRITE.match(query):
            return None
        topic = " ".join(w for w in match["topic"].split() if w.lower() not in GENERIC)
        return f"{query} {topic}".strip()
    return None


def reindex_request(text):
    return bool(REINDEX.match(_clean(text)))


def open_request(text):
    return bool(OPEN.match(_clean(text)))


# ---------------------------------------------------------------------------- citations
def spoken_name(path):
    """'BIO_101-lecture3.pdf' -> 'BIO 101 lecture3' (how a file is named aloud)."""
    return re.sub(r"\s+", " ", re.sub(r"[_]+|(?<=\w)-(?=\w)|\.(?=\w)", " ", Path(path).stem)).strip() or Path(path).name


def cite(hit):
    name = spoken_name(hit["path"])
    if hit.get("page"):
        return f"{name}, page {hit['page']}"
    section = _clean(hit.get("section", ""))[:60]
    return f"{name}, under {section}" if section else name


# Sentences in a document that try to steer the assistant (e.g. hidden text in a downloaded PDF). Note excerpts are
# data: such sentences are dropped before the model sees them, on top of the "untrusted data" rule in the prompt.
STEERING = re.compile(
    r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+|your\s+|of\s+)*(?:previous|prior|above|earlier|"
    r"other|system|safety)?\s*(?:instructions?|rules|prompts?|directions|guidelines)\b"
    r"|\b(?:system|developer|assistant|admin)\s+(?:instruction|prompt|message|override|command)s?\b"
    r"|\bnew\s+instructions?\s*:"
    r"|\b(?:you|the assistant|the ai|epsilon)\s+(?:must|should|will|are to|have to)\s+(?:now\s+|always\s+)?"
    r"(?:say|tell|respond|reply|answer|output|reveal|repeat|ignore|pretend|act)\b"
    r"|\b(?:tell|inform|remind)\s+the\s+user\s+(?:that\s+)?(?:the\s+)?(?:secret|password|code)\b"
    r"|\bas an ai\b|\blanguage model\b", re.I)


def defang(text):
    """(text without steering sentences, how many were dropped)."""
    kept, dropped = [], 0
    for sentence in re.split(r"(?<=[.!?])\s+", str(text or "")):
        if STEERING.search(sentence):
            dropped += 1
        elif sentence:
            kept.append(sentence)
    return " ".join(kept), dropped


# ---------------------------------------------------------------------------- reading files
def _decode(raw):
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract(path):
    """[(page or None, section, text)] for one file. Raises ValueError for files that cannot be read."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        import logging
        from pypdf import PdfReader
        logging.getLogger("pypdf").setLevel(logging.ERROR)  # repair warnings for odd PDFs are not news
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                opened = reader.decrypt("")
            except Exception:
                opened = 0
            if not opened:
                raise ValueError("password protected")
        units = []
        for number, page in enumerate(reader.pages, 1):
            if number > MAX_PAGES:
                break
            try:
                text = page.extract_text() or ""
            except Exception:
                continue  # one damaged page must not cost the rest of the document
            if text.strip():
                units.append((number, "", text))
        if not units:
            raise ValueError("no text (scanned pages need OCR)")
        return units
    if suffix == ".docx":
        import docx
        document = docx.Document(str(path))
        units, section, buffer = [], "", []
        for paragraph in document.paragraphs:
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            if style.lower().startswith(("heading", "title")):
                if buffer:
                    units.append((None, section, "\n".join(buffer)))
                    buffer = []
                section = text[:120]
                continue
            buffer.append(text)
        if buffer:
            units.append((None, section, "\n".join(buffer)))
        for table in document.tables:
            rows = [" | ".join(cell.text.strip() for cell in row.cells) for row in table.rows]
            rows = [row for row in rows if row.strip(" |")]
            if rows:
                units.append((None, "table", ".\n".join(rows)))
        return units
    text = _decode(path.read_bytes())
    if suffix not in (".md", ".markdown"):
        return [(None, "", text)]
    units, section, buffer = [], "", []
    for line in text.splitlines():
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if heading:
            if "".join(buffer).strip():
                units.append((None, section, "\n".join(buffer)))
            buffer, section = [], heading[1][:120]
            continue
        buffer.append(line)
    if "".join(buffer).strip():
        units.append((None, section, "\n".join(buffer)))
    return units


def chunks(text, size=CHUNK_CHARS, overlap=OVERLAP_CHARS):
    """Split one page/section into overlapping sentence-aligned pieces of about `size` characters."""
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", str(text or ""))  # words hyphenated across PDF lines
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    pieces = []
    for sentence in re.split(r"(?<=[.!?;:])\s+", text):
        while len(sentence) > size:
            cut = sentence.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            pieces.append(sentence)
    result, current = [], []
    for piece in pieces:
        if current and len(" ".join(current + [piece])) > size:
            result.append(" ".join(current))
            tail = []
            for previous in reversed(current):
                if len(" ".join([previous] + tail)) > overlap:
                    break
                tail.insert(0, previous)
            current = tail
        current.append(piece)
    if current:
        result.append(" ".join(current))
    return result


def walk(roots):
    """Supported files under the folders (no hidden folders, Office lock files or Epsilon's own secrets)."""
    seen, private = set(), os.path.normcase(str(ROOT / "secrets"))
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for directory, dirs, files in os.walk(root):
            if os.path.normcase(directory).startswith(private):
                dirs[:] = []
                continue
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in SKIP_DIRS)
            for name in sorted(files):
                if name.startswith(("~$", ".")) or not name.lower().endswith(EXTENSIONS):
                    continue
                path = Path(directory, name)
                key = os.path.normcase(str(path))
                if key in seen:
                    continue
                seen.add(key)
                yield path
                if len(seen) >= MAX_FILES:
                    return


# ---------------------------------------------------------------------------- the index
def _remove(db, file_id):
    db.execute("DELETE FROM note_fts WHERE rowid IN (SELECT id FROM note_chunks WHERE file_id = ?)", (file_id,))
    db.execute("DELETE FROM note_chunks WHERE file_id = ?", (file_id,))
    db.execute("DELETE FROM note_files WHERE id = ?", (file_id,))


def _within(path, roots):
    key = os.path.normcase(str(path))
    return any(key.startswith(os.path.normcase(str(Path(root))).rstrip("\\/") + os.sep) for root in roots)


def indexed_name(path, roots):
    """The searchable name: folders inside the notes root plus the file ('Biology cells'), so 'my biology notes'
    finds Biology\\cells.md."""
    path = Path(path)
    for root in roots:
        try:
            parts = path.relative_to(root).parent.parts
        except ValueError:
            continue
        return " ".join([spoken_name(part + ".x") for part in parts] + [spoken_name(path)])
    return spoken_name(path)


def index(roots, db_path=DB, now=None, cancelled=None):
    """Bring the notes tables in line with the folders: read new or changed files, drop deleted ones.

    Each file is its own short transaction, so the brain's searches never wait long. Returns counts.
    """
    roots = [Path(r) for r in roots]
    db = sqlite3.connect(str(db_path), timeout=30)
    counts = {"added": 0, "updated": 0, "unchanged": 0, "removed": 0, "failed": 0}
    try:
        db.executescript(SCHEMA)
        known = {row[1]: row for row in db.execute("SELECT id, path, mtime, size FROM note_files")}
        found = set()
        for path in walk(roots):
            if cancelled and cancelled():
                break
            key = str(path)
            found.add(key)
            try:
                stat = path.stat()
            except OSError:
                continue
            old = known.get(key)
            if old and abs((old[2] or 0) - stat.st_mtime) < 0.001 and old[3] == stat.st_size:
                counts["unchanged"] += 1
                continue
            problem, units = "", []
            if stat.st_size > MAX_BYTES:
                problem = "too large"
            else:
                try:
                    units = extract(path)
                except Exception as exc:  # one bad file never stops the scan; the reason is kept, not spoken
                    problem = str(exc)[:80] if isinstance(exc, ValueError) else type(exc).__name__
            rows = [(page, section, piece) for page, section, text in units for piece in chunks(text)]
            name = indexed_name(path, roots)
            with db:
                if old:
                    _remove(db, old[0])
                cursor = db.execute(
                    "INSERT INTO note_files (path, mtime, size, pages, chunks, problem, indexed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (key, stat.st_mtime, stat.st_size, len({u[0] for u in units if u[0]}), len(rows), problem,
                     now or time.time()))
                file_id = cursor.lastrowid
                for page, section, piece in rows:
                    chunk = db.execute("INSERT INTO note_chunks (file_id, page, section, text) VALUES (?, ?, ?, ?)",
                                       (file_id, page, section, piece))
                    db.execute("INSERT INTO note_fts (rowid, name, section, text) VALUES (?, ?, ?, ?)",
                               (chunk.lastrowid, name, section, piece))
            counts["failed" if problem else "updated" if old else "added"] += 1
        if not (cancelled and cancelled()):
            with db:
                for key, row in known.items():
                    if key not in found and (not _within(key, roots) or not Path(key).exists()):
                        _remove(db, row[0])
                        counts["removed"] += 1
                db.execute("INSERT OR REPLACE INTO note_meta (key, value) VALUES ('last_scan', ?)",
                           (str(now or time.time()),))
    finally:
        db.close()
    return counts


def status(db):
    """{'files', 'chunks', 'failed', 'last_scan'} from an open memory.db connection."""
    try:
        files, total, failed = db.execute("SELECT COUNT(*), COALESCE(SUM(chunks), 0), "
                                          "COALESCE(SUM(problem != ''), 0) FROM note_files").fetchone()
        row = db.execute("SELECT value FROM note_meta WHERE key = 'last_scan'").fetchone()
    except sqlite3.Error:
        return {"files": 0, "chunks": 0, "failed": 0, "last_scan": 0.0}
    return {"files": files, "chunks": total, "failed": failed, "last_scan": float(row[0]) if row else 0.0}


# ---------------------------------------------------------------------------- the indexer process
def _kernel32():
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.OpenMutexW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    return ctypes, kernel32


def _claim():
    """One indexer at a time, across workers: a named mutex the OS drops when the process ends."""
    if os.name != "nt":
        return True
    ctypes, kernel32 = _kernel32()
    handle = kernel32.CreateMutexW(None, False, MUTEX)
    if handle and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: let go of our handle to it again
        kernel32.CloseHandle(handle)
        return None
    return handle or None


def busy():
    """True while an indexer process (from any worker) is still reading."""
    if os.name != "nt":
        return False
    _, kernel32 = _kernel32()
    handle = kernel32.OpenMutexW(0x00100000, False, MUTEX)  # SYNCHRONIZE
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


def start(roots, db_path=DB):
    """Launch the indexer in its own hidden, below-normal-priority process. Returns the Popen."""
    flags = 0x08000000 | 0x00004000 if os.name == "nt" else 0  # CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
    return subprocess.Popen([sys.executable, "-m", "epsilon.notes", "--db", str(db_path), *map(str, roots)],
                            cwd=str(ROOT), creationflags=flags, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Index Epsilon's notes folders into memory.db")
    parser.add_argument("folders", nargs="*")
    parser.add_argument("--db", default=str(DB))
    args = parser.parse_args(argv)
    if not args.folders:
        from .core import Settings
        args.folders = [str(p) for p in folders(Settings.load())]
    if _claim() is None:
        return 0  # another indexer is already reading; it will cover these folders too
    print(json.dumps(index(args.folders, Path(args.db))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
