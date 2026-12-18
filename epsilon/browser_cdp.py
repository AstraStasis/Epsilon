"""Phase 18: Opt-In Playwright / Chrome DevTools Protocol (CDP) Browser Adapter.

Connects to an existing Chromium/Opera/Chrome/Edge instance running with
`--remote-debugging-port=9222` (or launches Playwright lazily when opted in) for reliable DOM
reading, HTML table-to-CSV export, multi-tab comparison, and confirmation-gated form filling.

`playwright` is imported strictly lazily; if missing or CDP isn't active, every method returns a
clear, non-crashing status message so standard browser tools keep working unchanged.
"""
import csv
from datetime import datetime
from pathlib import Path
import re

DEFAULT_EXPORTS_DIR = Path.home() / "Documents" / "Epsilon" / "Exports"
RISKY_FORM_WORDS = frozenset({
    "submit", "pay", "checkout", "purchase", "buy", "order", "transfer",
    "delete", "remove", "send", "confirm", "place order",
})


def is_risky_submit(label_or_selector):
    low = str(label_or_selector or "").lower()
    return any(w in low for w in RISKY_FORM_WORDS)


def _safe_slug(name):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(name or "table").strip()).strip("_")[:48] or "table"


class BrowserCDP:
    """Opt-in structured browser automation adapter over Chrome DevTools Protocol."""

    def __init__(self, endpoint="http://127.0.0.1:9222", *, export_dir=DEFAULT_EXPORTS_DIR, pages_provider=None):
        self.endpoint = str(endpoint or "http://127.0.0.1:9222").strip()
        self.export_dir = Path(export_dir)
        self._pages_provider = pages_provider

    def _with_pages(self, fn):
        if callable(self._pages_provider):
            pages = self._pages_provider()
            return fn(pages)
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return False, (
                "Playwright isn't installed yet. Install it with "
                "`uv pip install --python .\\.venv\\Scripts\\python.exe playwright` to enable CDP browser control."
            )
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(self.endpoint, timeout=4000)
                pages = []
                for ctx in browser.contexts:
                    pages.extend(ctx.pages)
                try:
                    return fn(pages)
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except Exception as exc:
            return False, (
                f"Couldn't connect to a CDP browser at {self.endpoint} "
                f"(launch your browser with --remote-debugging-port=9222): {exc}"
            )

    def _active_page(self, pages):
        if not pages:
            return None
        return pages[-1]

    def list_tabs(self):
        def _run(pages):
            tabs = [{"index": i, "title": p.title(), "url": p.url} for i, p in enumerate(pages)]
            return True, tabs
        return self._with_pages(_run)

    def read_dom(self, max_chars=5000):
        """Extracts clean visible text, title, URL, and links from the active browser tab."""
        def _run(pages):
            page = self._active_page(pages)
            if page is None:
                return False, "No open browser tabs found over CDP."
            text = str(page.inner_text("body") or "")
            cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()[:max(500, int(max_chars))]
            return True, {
                "title": page.title(),
                "url": page.url,
                "text": cleaned,
                "untrusted": True,
            }
        return self._with_pages(_run)

    def extract_table_csv(self, table_index=0, name="table"):
        """Extracts an HTML `<table>` from the active tab and saves it cleanly as a UTF-8 CSV."""
        def _run(pages):
            page = self._active_page(pages)
            if page is None:
                return False, "No open browser tabs found over CDP."
            tables = page.evaluate(
                """() => Array.from(document.querySelectorAll('table')).map(t =>
                    Array.from(t.querySelectorAll('tr')).map(r =>
                        Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim())
                    ).filter(r => r.length > 0)
                )"""
            )
            if not tables:
                return False, "I didn't find any HTML tables on the current page."
            idx = max(0, min(len(tables) - 1, int(table_index or 0)))
            rows = tables[idx]
            if not rows:
                return False, "That table was empty."
            self.export_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = self.export_dir / f"{stamp}_{_safe_slug(name)}.csv"
            with out_path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerows(rows)
            return True, {"path": str(out_path), "rows": len(rows), "cols": max(len(r) for r in rows)}
        return self._with_pages(_run)

    def compare_tabs(self, limit=4, chars_per_tab=1500):
        """Collects titles, URLs, and text excerpts across open tabs for structured comparison."""
        def _run(pages):
            if len(pages) < 2:
                return False, "Open at least two browser tabs so I can compare them."
            out = []
            for p in pages[-max(2, int(limit)):]:
                try:
                    body = str(p.inner_text("body") or "")
                except Exception:
                    body = ""
                out.append({
                    "title": p.title(),
                    "url": p.url,
                    "excerpt": " ".join(body.split())[:chars_per_tab],
                })
            return True, out
        return self._with_pages(_run)

    def fill_form(self, fields, *, submit_selector="", confirmed=False):
        """Fills named CSS selector -> value pairs; strictly requires `confirmed=True` before submitting."""
        if not isinstance(fields, dict) or not fields:
            return False, "Tell me which form fields and values to fill."
        if submit_selector and not confirmed:
            return False, (
                f"Filled preview only — submitting via '{submit_selector}' requires your explicit confirmation first."
            )
        if any(is_risky_submit(k) for k in fields) and not confirmed:
            return False, "That form looks like a payment or submission field — please confirm before I proceed."

        def _run(pages):
            page = self._active_page(pages)
            if page is None:
                return False, "No open browser tabs found over CDP."
            filled = []
            for selector, value in fields.items():
                page.fill(str(selector), str(value))
                filled.append(str(selector))
            submitted = False
            if submit_selector and confirmed:
                page.click(str(submit_selector))
                submitted = True
            return True, {"filled": filled, "submitted": submitted}
        return self._with_pages(_run)
