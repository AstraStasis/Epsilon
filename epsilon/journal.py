"""Phase 18: Personal Voice Journal & Habit Tracker (100% local SQLite in memory.db).

Supports daily voice reflections ("Journal: finished the API today..."), mood tagging, habit
check-ins ("Log workout", "Did I meditate today?"), consecutive-day streak computation, and
concise weekly summaries.
"""
import contextlib
from datetime import date, datetime, timedelta
import sqlite3
from .core import ROOT

DEFAULT_DB = ROOT / "memory.db"


def _norm_habit(name):
    return " ".join(str(name or "").strip().lower().split())


class JournalStore:
    """SQLite-backed private journal entries and daily habit streaks."""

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
                "CREATE TABLE IF NOT EXISTS journal_entries ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "entry_date TEXT NOT NULL, "
                "mood TEXT NOT NULL DEFAULT '', "
                "text TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS habits ("
                "habit TEXT NOT NULL, "
                "display_name TEXT NOT NULL, "
                "day TEXT NOT NULL, "
                "created_at TEXT NOT NULL, "
                "PRIMARY KEY (habit, day))"
            )

    def add_entry(self, text, mood="", *, entry_date=None):
        body = " ".join(str(text or "").split())
        if not body:
            return False, "What would you like me to write in your journal?"
        day = entry_date or date.today().isoformat()
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO journal_entries (entry_date, mood, text, created_at) VALUES (?, ?, ?, ?)",
                (str(day), str(mood or "").strip().lower()[:32], body[:4000], now),
            )
        return True, "Saved your journal entry."

    def recent_entries(self, limit=7):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, entry_date, mood, text, created_at FROM journal_entries "
                "ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit or 7)),),
            ).fetchall()
        return [{"id": r[0], "date": r[1], "mood": r[2], "text": r[3], "created_at": r[4]} for r in rows]

    def log_habit(self, name, *, day=None):
        key = _norm_habit(name)
        if not key:
            return False, "Which habit did you complete?"
        day_str = (day.isoformat() if isinstance(day, date) else str(day or date.today().isoformat()))
        now = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO habits (habit, display_name, day, created_at) VALUES (?, ?, ?, ?)",
                (key, str(name).strip(), day_str, now),
            )
        count = self.streak(key, today=date.fromisoformat(day_str))
        return True, f"Logged '{str(name).strip()}' — current streak: {count} day{'s' if count != 1 else ''}."

    def streak(self, name, *, today=None):
        """Counts consecutive days up to `today` (or yesterday if not yet logged today)."""
        key = _norm_habit(name)
        if not key:
            return 0
        ref = today or date.today()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT day FROM habits WHERE habit = ? ORDER BY day DESC",
                (key,),
            ).fetchall()
        days = {r[0] for r in rows}
        if not days:
            return 0
        cursor = ref if ref.isoformat() in days else (ref - timedelta(days=1))
        count = 0
        while cursor.isoformat() in days:
            count += 1
            cursor -= timedelta(days=1)
        return count

    def list_habits(self, *, today=None):
        ref = today or date.today()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT habit, display_name FROM habits ORDER BY habit ASC"
            ).fetchall()
        out = []
        for key, display in rows:
            out.append({
                "habit": display,
                "streak": self.streak(key, today=ref),
            })
        return out

    def weekly_summary(self, *, today=None):
        ref = today or date.today()
        since = (ref - timedelta(days=6)).isoformat()
        with self._connect() as conn:
            entries = conn.execute(
                "SELECT entry_date, mood, text FROM journal_entries WHERE entry_date >= ? ORDER BY entry_date ASC",
                (since,),
            ).fetchall()
            habit_rows = conn.execute(
                "SELECT display_name, COUNT(*) FROM habits WHERE day >= ? GROUP BY habit ORDER BY COUNT(*) DESC",
                (since,),
            ).fetchall()
        parts = []
        if entries:
            parts.append(f"You wrote {len(entries)} journal entr{'ies' if len(entries) != 1 else 'y'} in the last 7 days.")
        else:
            parts.append("No journal entries logged in the last 7 days.")
        if habit_rows:
            bits = ", ".join(f"{name} ({cnt}/7)" for name, cnt in habit_rows[:5])
            parts.append(f"Habits: {bits}.")
        return {
            "entries": len(entries),
            "habits": [{"name": n, "days": c} for n, c in habit_rows],
            "spoken": " ".join(parts),
        }
