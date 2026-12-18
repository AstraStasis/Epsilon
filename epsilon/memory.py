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
from . import notes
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
CREATE TABLE IF NOT EXISTS typed_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    entities TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'conversation',
    confidence REAL NOT NULL DEFAULT 0.9,
    supersedes INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    expires_at REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS typed_memory_fts USING fts5(content, entities);
"""

MEMORY_KINDS = frozenset({"user_fact", "episode", "task", "verified_knowledge", "document_chunk"})


def _terms(text):
    return list(dict.fromkeys(w for w in re.findall(r"[\w']+", fold(text)) if len(w) > 2 and w not in COMMON))


def _match(text):
    words = [w.replace('"', "") for w in _terms(text)[:14]]
    return " OR ".join(f'"{w}"' for w in words if w)


def _note_terms(text):
    """Search terms for notes: also short numbers ('chapter 4', 'lecture 17'), which matter in study material."""
    return list(dict.fromkeys(_terms(text) + re.findall(r"\b\d{1,2}\b", fold(text))))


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
        self.db.executescript(SCHEMA + notes.SCHEMA)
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

    # ------------------------------------------------------------------ the owner's notes (Phase 12, notes.py)
    def search_notes(self, query, limit=4, per_file=2):
        """Note chunks relevant to the query, best first: {path, page, section, text, mtime, score}.

        The index is filled by notes.py's indexer process; it is empty when no notes folder is configured."""
        wanted = [w.replace('"', "") for w in _note_terms(query)[:16]]
        expression = " OR ".join(f'"{w}"' for w in wanted if w)
        if not expression:
            return []
        with self.lock:
            try:
                rows = self.db.execute(
                    "SELECT c.id, f.path, f.mtime, c.page, c.section, c.text, note_fts.name, bm25(note_fts) "
                    "FROM note_fts JOIN note_chunks c ON c.id = note_fts.rowid JOIN note_files f ON f.id = c.file_id "
                    "WHERE note_fts MATCH ? ORDER BY bm25(note_fts) LIMIT 30", (expression,)).fetchall()
            except sqlite3.Error:
                return []
        found = []
        for chunk_id, path, mtime, page, section, text, name, rank in rows:
            have = set(_note_terms(f"{name} {section or ''} {text}"))
            score = len(set(wanted) & have) / len(set(wanted))
            if score >= 0.3:
                found.append({"id": chunk_id, "path": path, "mtime": mtime, "page": page, "section": section or "",
                              "text": text, "score": round(score, 2), "rank": rank})
        found.sort(key=lambda hit: (-hit["score"], hit["rank"]))
        picked, per = [], {}
        for hit in found:
            if per.get(hit["path"], 0) < per_file:
                per[hit["path"]] = per.get(hit["path"], 0) + 1
                picked.append(hit)
            if len(picked) >= limit:
                break
        return picked

    def notes_status(self):
        with self.lock:
            return notes.status(self.db)

    # ------------------------------------------------------------------ unified typed memory API
    def put_typed(self, kind, content, *, entities=(), source="conversation", confidence=0.9,
                  supersedes=None, ttl_seconds=None, now=None):
        """Stores a typed memory record (`user_fact`, `episode`, `task`, `verified_knowledge`, `document_chunk`)."""
        kind = str(kind or "").strip().lower()
        if kind not in MEMORY_KINDS:
            raise ValueError(f"Unsupported memory kind: {kind!r}")
        text = re.sub(r"\s+", " ", str(content or "")).strip()
        if not text:
            return None
        ts = time.time() if now is None else float(now)
        expires = (ts + float(ttl_seconds)) if ttl_seconds is not None else None
        ent_list = [str(e).strip() for e in (entities or ()) if str(e).strip()]
        ent_json = json.dumps(ent_list, ensure_ascii=False)
        conf = max(0.0, min(1.0, float(confidence)))
        with self.lock:
            if supersedes is not None:
                self.db.execute("UPDATE typed_memory SET active = 0 WHERE id = ?", (int(supersedes),))
            cur = self.db.execute(
                "INSERT INTO typed_memory (kind, content, entities, source, confidence, supersedes, active, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (kind, text[:4000], ent_json, str(source or "conversation")[:80], conf,
                 int(supersedes) if supersedes is not None else None, ts, expires),
            )
            row_id = cur.lastrowid
            self.db.execute(
                "INSERT INTO typed_memory_fts (rowid, content, entities) VALUES (?, ?, ?)",
                (row_id, text[:4000], " ".join(ent_list)),
            )
            self.db.commit()
            return row_id

    def supersede(self, old_id, new_content, *, source="conversation", confidence=0.95, entities=None, now=None):
        """Marks `old_id` inactive and inserts a superseding typed record with provenance link."""
        with self.lock:
            row = self.db.execute(
                "SELECT kind, entities FROM typed_memory WHERE id = ?", (int(old_id),)
            ).fetchone()
        if not row:
            return None
        kind, old_ent_json = row
        if entities is None:
            try:
                entities = json.loads(old_ent_json or "[]")
            except ValueError:
                entities = []
        return self.put_typed(
            kind, new_content, entities=entities, source=source,
            confidence=confidence, supersedes=int(old_id), now=now,
        )

    def delete_typed(self, row_id):
        with self.lock:
            cur = self.db.execute("DELETE FROM typed_memory WHERE id = ?", (int(row_id),))
            self.db.execute("DELETE FROM typed_memory_fts WHERE rowid = ?", (int(row_id),))
            self.db.commit()
            return cur.rowcount > 0

    def query_typed(self, query="", *, kind=None, limit=10, include_expired=False,
                    include_superseded=False, now=None):
        """Searches typed memory via FTS5 (or lists most recent when `query` is empty)."""
        ts = time.time() if now is None else float(now)
        lim = max(1, min(100, int(limit or 10)))
        clauses, params = [], []
        if not include_superseded:
            clauses.append("m.active = 1")
        if not include_expired:
            clauses.append("(m.expires_at IS NULL OR m.expires_at > ?)")
            params.append(ts)
        if kind:
            clauses.append("m.kind = ?")
            params.append(str(kind).strip().lower())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        expr = _match(query) if str(query or "").strip() else ""
        with self.lock:
            if expr:
                sql = (
                    "SELECT m.id, m.kind, m.content, m.entities, m.source, m.confidence, "
                    "m.supersedes, m.active, m.created_at, m.expires_at "
                    "FROM typed_memory_fts f JOIN typed_memory m ON m.id = f.rowid "
                    f"{where + (' AND ' if where else 'WHERE ')}typed_memory_fts MATCH ? "
                    "ORDER BY bm25(typed_memory_fts), m.created_at DESC LIMIT ?"
                )
                rows = self.db.execute(sql, (*params, expr, lim)).fetchall()
            else:
                sql = (
                    "SELECT m.id, m.kind, m.content, m.entities, m.source, m.confidence, "
                    "m.supersedes, m.active, m.created_at, m.expires_at "
                    f"FROM typed_memory m {where} ORDER BY m.created_at DESC, m.id DESC LIMIT ?"
                )
                rows = self.db.execute(sql, (*params, lim)).fetchall()
        out = []
        for r in rows:
            try:
                ents = json.loads(r[3] or "[]")
            except ValueError:
                ents = []
            out.append({
                "id": r[0], "kind": r[1], "content": r[2], "entities": ents,
                "source": r[4], "confidence": r[5], "supersedes": r[6],
                "active": bool(r[7]), "created_at": r[8], "expires_at": r[9],
            })
        return out

    def import_legacy_json(self, path, *, kind="user_fact", source="legacy_json"):
        """Non-destructively imports entries from a legacy JSON file (e.g. memory.json) into typed_memory."""
        from pathlib import Path
        p = Path(path)
        if not p.is_file():
            return 0
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        existing = {fold(item["content"]) for item in self.query_typed(limit=500, include_expired=True)}
        items = []
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, str):
                    items.append(entry)
                elif isinstance(entry, dict):
                    txt = entry.get("text") or entry.get("fact") or entry.get("content") or ""
                    if txt:
                        items.append(str(txt))
        elif isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, (str, int, float)) and str(v).strip():
                    items.append(f"{k}: {v}")
        imported = 0
        for txt in items:
            if fold(txt) and fold(txt) not in existing:
                if self.put_typed(kind, txt, source=source, confidence=0.95):
                    existing.add(fold(txt))
                    imported += 1
        return imported

    def delete_fact_by_id(self, row_id):
        with self.lock:
            cur = self.db.execute("DELETE FROM facts WHERE id = ?", (int(row_id),))
            self.db.execute("DELETE FROM facts_fts WHERE rowid = ?", (int(row_id),))
            self.db.commit()
            return cur.rowcount > 0

    def list_facts_with_ids(self, query="", limit=30):
        """Lists stored user facts with row IDs for the Control Center memory browser."""
        q = str(query or "").strip().lower()
        with self.lock:
            rows = self.db.execute(
                "SELECT id, text, origin, created FROM facts ORDER BY created DESC, id DESC"
            ).fetchall()
        out = []
        for row_id, text, origin, created in rows:
            if q and q not in text.lower():
                continue
            out.append({"id": row_id, "content": text, "origin": origin, "created": created})
            if len(out) >= max(1, int(limit or 30)):
                break
        return out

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
