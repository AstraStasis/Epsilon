"""Phase 17: Named Browser Tab Workspaces backed by local memory.db.

Lets the user save, list, restore, and delete named groups of URLs (e.g. "Save these tabs as
thesis workspace", "Open my coding workspace"). Only verified http/https URLs are stored or opened.
"""
import contextlib
import json
import sqlite3
import time
from urllib.parse import urlparse
import webbrowser
from .core import ROOT

DEFAULT_DB = ROOT / "memory.db"


def _safe_url(url):
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text and "." in text and " " not in text:
        text = "https://" + text
    try:
        parsed = urlparse(text)
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return text


def _norm_name(name):
    return " ".join(str(name or "").strip().lower().split())


class TabWorkspaces:
    """Stores named URL collections in SQLite (`tab_workspaces` table in memory.db)."""

    def __init__(self, db_path=DEFAULT_DB):
        self.db_path = db_path
        self._init_db()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self):
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tab_workspaces ("
                "name TEXT PRIMARY KEY, "
                "display_name TEXT NOT NULL, "
                "urls_json TEXT NOT NULL, "
                "updated_at REAL NOT NULL)"
            )

    def save(self, name, urls):
        key = _norm_name(name)
        if not key:
            return False, "Give the workspace a name first."
        cleaned = []
        seen = set()
        for raw in urls or ():
            safe = _safe_url(raw)
            if safe and safe not in seen:
                seen.add(safe)
                cleaned.append(safe)
        if not cleaned:
            return False, "No valid web URLs were provided to save."
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tab_workspaces (name, display_name, urls_json, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET display_name=excluded.display_name, "
                "urls_json=excluded.urls_json, updated_at=excluded.updated_at",
                (key, str(name).strip(), json.dumps(cleaned), time.time()),
            )
        return True, f"Saved workspace '{str(name).strip()}' with {len(cleaned)} tab{'s' if len(cleaned) != 1 else ''}."

    def get(self, name):
        key = _norm_name(name)
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT display_name, urls_json, updated_at FROM tab_workspaces WHERE name = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        try:
            urls = json.loads(row[1])
        except ValueError:
            urls = []
        return {"name": row[0], "urls": urls, "updated_at": row[2]}

    def list_all(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT display_name, urls_json, updated_at FROM tab_workspaces ORDER BY updated_at DESC"
            ).fetchall()
        out = []
        for display_name, urls_json, updated_at in rows:
            try:
                urls = json.loads(urls_json)
            except ValueError:
                urls = []
            out.append({"name": display_name, "count": len(urls), "urls": urls, "updated_at": updated_at})
        return out

    def delete(self, name):
        key = _norm_name(name)
        if not key:
            return False, "Which workspace should I delete?"
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM tab_workspaces WHERE name = ?", (key,))
        if cur.rowcount == 0:
            return False, f"I don't have a workspace named '{name}'."
        return True, f"Deleted workspace '{name}'."

    def restore(self, name, *, opener=None):
        ws = self.get(name)
        if not ws:
            return False, f"I don't have a saved workspace named '{name}'."
        open_fn = opener or webbrowser.open_new_tab
        opened = 0
        for url in ws["urls"]:
            safe = _safe_url(url)
            if not safe:
                continue
            try:
                open_fn(safe)
                opened += 1
            except Exception:
                continue
        if not opened:
            return False, f"Couldn't open any tabs for workspace '{ws['name']}'."
        return True, f"Opened {opened} tab{'s' if opened != 1 else ''} for your {ws['name']} workspace."
