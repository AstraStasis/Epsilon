"""Phase 18: Voice-Logged Personal Expense Tracker (100% local SQLite in memory.db).

Supports natural phrasing like "Log 180 pesos for coffee", "Spent 450 on groceries",
"How much did I spend on food this week?", and CSV export for spreadsheets.
"""
import contextlib
import csv
from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
from .core import ROOT

DEFAULT_DB = ROOT / "memory.db"

_CATEGORY_HINTS = {
    "food": ("coffee", "lunch", "dinner", "breakfast", "snack", "food", "restaurant", "milk tea", "ramen", "burger", "pizza", "meal"),
    "groceries": ("groceries", "grocery", "supermarket", "market", "rice", "eggs", "milk", "water"),
    "transport": ("grab", "uber", "taxi", "jeep", "bus", "train", "mrt", "lrt", "gas", "fuel", "fare", "parking", "toll"),
    "bills": ("electric", "electricity", "meralco", "internet", "converge", "water bill", "rent", "phone", "load", "subscription"),
    "shopping": ("shopee", "lazada", "clothes", "shoes", "keyboard", "mouse", "cable", "esp32", "hardware", "book"),
    "health": ("medicine", "pharmacy", "doctor", "dentist", "vitamins", "gym"),
}

_CURRENCY_MAP = {
    "₱": "PHP", "php": "PHP", "peso": "PHP", "pesos": "PHP", "p": "PHP",
    "$": "USD", "usd": "USD", "dollar": "USD", "dollars": "USD",
    "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "¥": "JPY", "jpy": "JPY", "yen": "JPY",
}

_AMOUNT_RE = re.compile(
    r"(?:(₱|\$|€|¥)\s*)?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d{1,2})?)\s*(pesos?|php|usd|dollars?|euros?|eur|yen|jpy)?\b",
    re.I,
)


def infer_category(note):
    low = str(note or "").lower()
    for cat, keywords in _CATEGORY_HINTS.items():
        if any(k in low for k in keywords):
            return cat
    return "general"


def parse_expense(text, default_currency="PHP"):
    """Parses a voice utterance into `{amount, currency, category, note}` or returns None."""
    raw = str(text or "").strip()
    m = _AMOUNT_RE.search(raw)
    if not m:
        return None
    sym, num_str, unit = m.groups()
    try:
        amount = round(float(num_str.replace(",", "")), 2)
    except ValueError:
        return None
    if amount <= 0:
        return None
    cur_key = (sym or unit or "").lower()
    currency = _CURRENCY_MAP.get(cur_key, default_currency)
    # Extract description after "for" / "on" or remainder
    after = raw[m.end():].strip(" .,-")
    m_desc = re.search(r"\b(?:for|on|at)\s+(.+)$", after, re.I) or re.search(r"\b(?:for|on)\s+(.+)$", raw, re.I)
    note = (m_desc.group(1) if m_desc else after).strip(" .!?")
    note = re.sub(r"\b(?:today|yesterday|just now|please)\b", "", note, flags=re.I).strip(" .,-")
    if not note:
        note = "expense"
    return {
        "amount": amount,
        "currency": currency,
        "category": infer_category(note),
        "note": note[:120],
    }


class ExpenseLedger:
    """SQLite-backed personal expense log inside memory.db."""

    def __init__(self, db_path=DEFAULT_DB, default_currency="PHP"):
        self.db_path = db_path
        self.default_currency = default_currency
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
                "CREATE TABLE IF NOT EXISTS expenses ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "amount REAL NOT NULL, "
                "currency TEXT NOT NULL, "
                "category TEXT NOT NULL, "
                "note TEXT NOT NULL, "
                "created_at TEXT NOT NULL)"
            )

    def add(self, amount, note="", *, category="", currency=None, created_at=None):
        val = round(float(amount), 2)
        if val <= 0:
            return False, "Expense amount must be greater than zero."
        cur = str(currency or self.default_currency).upper()
        cat = str(category or "").strip().lower() or infer_category(note)
        desc = str(note or "expense").strip()[:120]
        ts = created_at or datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO expenses (amount, currency, category, note, created_at) VALUES (?, ?, ?, ?, ?)",
                (val, cur, cat, desc, ts),
            )
        amt_str = f"{int(val)}" if val.is_integer() else f"{val:.2f}"
        return True, f"Logged {amt_str} {cur} for {desc} under {cat}."

    def log_utterance(self, text):
        parsed = parse_expense(text, default_currency=self.default_currency)
        if not parsed:
            return False, "Tell me the amount and what it was for, like 'log 180 pesos for coffee'."
        return self.add(parsed["amount"], parsed["note"], category=parsed["category"], currency=parsed["currency"])

    def _period_start(self, period, now=None):
        now = now or datetime.now()
        p = str(period or "week").strip().lower()
        if p in ("today", "day"):
            return now.replace(hour=0, minute=0, second=0, microsecond=0)
        if p in ("week", "this week", "7d"):
            return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        if p in ("month", "this month", "30d"):
            return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return datetime(1970, 1, 1)

    def summary(self, period="week", category="", now=None):
        start = self._period_start(period, now=now).isoformat(timespec="seconds")
        cat = str(category or "").strip().lower()
        with self._connect() as conn:
            if cat:
                rows = conn.execute(
                    "SELECT amount, currency, category, note, created_at FROM expenses "
                    "WHERE created_at >= ? AND LOWER(category) = ? ORDER BY created_at DESC",
                    (start, cat),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT amount, currency, category, note, created_at FROM expenses "
                    "WHERE created_at >= ? ORDER BY created_at DESC",
                    (start,),
                ).fetchall()
        totals = {}
        by_cat = {}
        for amount, cur, c, _, _ in rows:
            totals[cur] = round(totals.get(cur, 0.0) + float(amount), 2)
            by_cat[c] = round(by_cat.get(c, 0.0) + float(amount), 2)
        if not rows:
            scope = f" on {cat}" if cat else ""
            return {"count": 0, "totals": {}, "by_category": {},
                    "spoken": f"You haven't logged any expenses{scope} for {period}."}
        total_str = ", ".join(
            f"{int(v) if v.is_integer() else f'{v:.2f}'} {k}" for k, v in totals.items()
        )
        scope = f" on {cat}" if cat else ""
        top_cats = sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True)[:3]
        breakdown = "" if cat else " Top categories: " + ", ".join(f"{k} ({round(v)})" for k, v in top_cats) + "."
        spoken = f"You spent {total_str}{scope} ({len(rows)} entr{'ies' if len(rows) != 1 else 'y'}) for {period}.{breakdown}"
        return {"count": len(rows), "totals": totals, "by_category": by_cat, "spoken": spoken}

    def export_csv(self, output_path):
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, created_at, amount, currency, category, note FROM expenses ORDER BY created_at ASC"
            ).fetchall()
        with out.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["id", "created_at", "amount", "currency", "category", "note"])
            w.writerows(rows)
        return True, f"Exported {len(rows)} expense{'s' if len(rows) != 1 else ''} to {out.name}."
