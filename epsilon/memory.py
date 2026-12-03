"""Long-term memory, stored only on this PC (memory.db, SQLite full-text search).

knowledge  - facts verified from web sources, with the sources and an expiry for time-sensitive ones
episodes   - short summaries of older conversation that fell out of the 20-message window
facts      - things learned about the user from what they said (explicit "remember X" stays in memory.json)
"""
import json
import re
import sqlite3
import threading
import time
from .core import ROOT
from .knowledge import COMMON, TIME_SENSITIVE, fold

DAY = 86400.0
SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge (id INTEGER PRIMARY KEY AUTOINCREMENT, question TEXT, subject TEXT, answer TEXT,
    sources TEXT, evidence TEXT, learned_at REAL, expires_at REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(question, subject, answer, evidence);
CREATE TABLE IF NOT EXISTS episodes (id INTEGER PRIMARY KEY, summary TEXT, started REAL, ended REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(summary);
CREATE TABLE IF NOT EXISTS facts (id INTEGER PRIMARY KEY, text TEXT, origin TEXT, created REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text);
"""


def _terms(text):
    return list(dict.fromkeys(w for w in re.findall(r"[\w']+", fold(text)) if len(w) > 2 and w not in COMMON))


def _match(text):
    words = [w.replace('"', "") for w in _terms(text)[:14]]
    return " OR ".join(f'"{w}"' for w in words if w)


def overlap(query, text):
    wanted = set(_terms(query))
    return len(wanted & set(_terms(text))) / len(wanted) if wanted else 0.0


def current_facts(facts):
    """Resolve narrowly recognized single-value preferences, newest/most authoritative first.

    Keep original records on disk; do not guess that unrelated statements conflict.
    """
    result, seen, slots = [], set(), set()
    for text in facts:
        canonical = fold(text).replace("favourite", "favorite").replace("colour", "color")
        match = re.fullmatch(r"(?:(?:my|the user's|the user s|your) )?"
                             r"(favorite [a-z ]{1,35}|name|birthday) (?:is|was) (.+)", canonical)
        slot = match[1] if match else None
        if canonical in seen or slot and slot in slots:
            continue
        seen.add(canonical)
        if slot:
            slots.add(slot)
        result.append(text)
    return result


class LongTermMemory:
    def __init__(self, path=None):
        self.path = path or ROOT / "memory.db"
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    # ------------------------------------------------------------------ knowledge
    def learn(self, question, subject, answer, sources, evidence, now=None):
        """Store a verified answer with its sources. Time-sensitive facts expire after a day."""
        now = now or time.time()
        ttl = DAY if TIME_SENSITIVE.search(question + " " + answer) else 180 * DAY
        with self.lock:
            # A newer verified answer to the same question replaces the older one.
            for row_id, old_question in self.db.execute("SELECT id, question FROM knowledge").fetchall():
                if fold(old_question) == fold(question):
                    self._delete_knowledge(row_id)
            cursor = self.db.execute(
                "INSERT INTO knowledge (question, subject, answer, sources, evidence, learned_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (question, subject, answer, json.dumps(sources, ensure_ascii=False), evidence[:6000], now, now + ttl))
            self.db.execute("INSERT INTO knowledge_fts (rowid, question, subject, answer, evidence) VALUES (?, ?, ?, ?, ?)",
                            (cursor.lastrowid, question, subject, answer, evidence[:6000]))
            self.db.commit()
            return cursor.lastrowid

    def _delete_knowledge(self, row_id):
        self.db.execute("DELETE FROM knowledge WHERE id = ?", (row_id,))
        self.db.execute("DELETE FROM knowledge_fts WHERE rowid = ?", (row_id,))

    def forget_knowledge(self, row_id):
        with self.lock:
            self._delete_knowledge(row_id)
            self.db.commit()

    def recall(self, query, limit=3, include_expired=False, now=None):
        """Stored knowledge relevant to the query, best first, with an overlap score (0-1)."""
        expression = _match(query)
        if not expression:
            return []
        now = now or time.time()
        with self.lock:
            rows = self.db.execute(
                "SELECT k.id, k.question, k.subject, k.answer, k.sources, k.evidence, k.learned_at, k.expires_at "
                "FROM knowledge_fts f JOIN knowledge k ON k.id = f.rowid WHERE knowledge_fts MATCH ? "
                "ORDER BY bm25(knowledge_fts) LIMIT 12", (expression,)).fetchall()
        found = []
        for row_id, question, subject, answer, sources, evidence, learned, expires in rows:
            if expires < now and not include_expired:
                continue
            score = max(overlap(query, question), overlap(query, f"{subject} {question} {answer}") * 0.9)
            found.append({"id": row_id, "question": question, "subject": subject, "answer": answer,
                          "sources": json.loads(sources or "[]"), "evidence": evidence, "learned_at": learned,
                          "expired": expires < now, "score": round(score, 2)})
        return sorted(found, key=lambda r: -r["score"])[:limit]

    # ------------------------------------------------------------------ episodes
    def add_episode(self, summary, started, ended):
        summary = summary.strip()
        if not summary:
            return
        with self.lock:
            cursor = self.db.execute("INSERT INTO episodes (summary, started, ended) VALUES (?, ?, ?)",
                                     (summary, started, ended))
            self.db.execute("INSERT INTO episodes_fts (rowid, summary) VALUES (?, ?)", (cursor.lastrowid, summary))
            self.db.commit()

    def episodes(self, query, limit=2):
        expression = _match(query)
        if not expression:
            return []
        with self.lock:
            rows = self.db.execute(
                "SELECT e.summary, e.ended FROM episodes_fts f JOIN episodes e ON e.id = f.rowid "
                "WHERE episodes_fts MATCH ? ORDER BY bm25(episodes_fts) LIMIT ?", (expression, limit * 3)).fetchall()
        return [{"summary": s, "at": at} for s, at in rows if overlap(query, s) >= 0.25][:limit]

    def recent_episodes(self, limit=8):
        with self.lock:
            rows = self.db.execute("SELECT summary, ended FROM episodes ORDER BY ended DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return [{"summary": text, "at": ended} for text, ended in reversed(rows)]

    # ------------------------------------------------------------------ facts about the user
    def add_fact(self, text, origin="learned", now=None):
        text = re.sub(r"\s+", " ", str(text or "")).strip().rstrip(".")
        if len(text) < 4:
            return False
        with self.lock:
            existing = self.db.execute("SELECT id, text FROM facts").fetchall()
            for row_id, old in existing:
                if fold(old) == fold(text) or (overlap(text, old) >= 0.8 and overlap(old, text) >= 0.8):
                    if origin == "explicit":
                        self.db.execute("UPDATE facts SET origin = 'explicit', created = ? WHERE id = ?",
                                        (now if now is not None else time.time(), row_id))
                        self.db.commit()
                    return False
            cursor = self.db.execute("INSERT INTO facts (text, origin, created) VALUES (?, ?, ?)",
                                     (text, origin, now or time.time()))
            self.db.execute("INSERT INTO facts_fts (rowid, text) VALUES (?, ?)", (cursor.lastrowid, text))
            self.db.commit()
            return True

    def facts(self, limit=40):
        with self.lock:
            rows = self.db.execute("SELECT text FROM facts ORDER BY (origin = 'explicit') DESC, created DESC, id DESC").fetchall()
        return current_facts([t for (t,) in rows])[:limit]

    def forget(self, text):
        """Removes learned facts and stored knowledge matching the description. Returns how many."""
        removed = 0
        with self.lock:
            for row_id, fact in self.db.execute("SELECT id, text FROM facts").fetchall():
                if overlap(text, fact) >= 0.6:
                    self.db.execute("DELETE FROM facts WHERE id = ?", (row_id,))
                    self.db.execute("DELETE FROM facts_fts WHERE rowid = ?", (row_id,))
                    removed += 1
            for row_id, question, answer in self.db.execute("SELECT id, question, answer FROM knowledge").fetchall():
                if overlap(text, f"{question} {answer}") >= 0.6:
                    self._delete_knowledge(row_id)
                    removed += 1
            self.db.commit()
        return removed

    # ------------------------------------------------------------------ prompt context
    def context_for(self, text, now=None, include_facts=True):
        """A compact block for the system prompt: relevant memories only, dated."""
        now = now or time.time()
        lines = []
        facts = self.facts(15) if include_facts else []
        if facts:
            lines.append("Things you have learned about the user: " + "; ".join(facts) + ".")
        for episode in self.episodes(text):
            lines.append(f"From an earlier conversation ({time.strftime('%d %b %Y', time.localtime(episode['at']))}): "
                         f"{episode['summary']}")
        for item in self.recall(text, limit=2, now=now):
            if item["score"] >= 0.5:
                publisher = ", ".join(s.get("publisher", "") for s in item["sources"][:2])
                lines.append(f"Verified earlier from {publisher} "
                             f"({time.strftime('%d %b %Y', time.localtime(item['learned_at']))}): {item['answer']}")
        if not lines:
            return ""
        return ("Long-term memory (use only when relevant; it may be outdated):\n- " + "\n- ".join(lines))
