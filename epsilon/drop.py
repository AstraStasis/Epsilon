"""Phase 15: Phone <-> PC Instant Drop over the existing Tailscale WebSocket bridge."""
import base64
from pathlib import Path
import re
import time
from urllib.parse import urlparse
from .core import ROOT

MAX_DROP_BYTES = 10 * 1024 * 1024  # 10 MB cap for phone-to-PC drops
BLOCKED_SUFFIXES = {
    ".exe", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".scr", ".com", ".pif", ".dll", ".reg"
}


def default_drop_folder():
    try:
        from . import computer
        folder = Path(computer._resolve_folder("desktop")) / "FromPhone"
    except Exception:
        folder = ROOT / "generated" / "FromPhone"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _safe_filename(name):
    base = Path(str(name or "").replace("\\", "/")).name
    cleaned = re.sub(r"[^a-zA-Z0-9._ -]+", "_", base).strip(" .")
    if not cleaned:
        cleaned = f"drop_{time.strftime('%Y%m%d_%H%M%S')}.bin"
    return cleaned[:120]


def receive_from_phone(payload, dest_folder=None):
    """Handle an incoming phone drop ({text, url, name, data_b64}). Returns (ok, message, info)."""
    if not isinstance(payload, dict):
        return False, "Invalid drop payload.", {}
    text = str(payload.get("text") or "").strip()
    url = str(payload.get("url") or "").strip()
    data_b64 = str(payload.get("data_b64") or "").strip()
    name = str(payload.get("name") or "").strip()

    if data_b64:
        try:
            raw = base64.b64decode(data_b64, validate=True)
        except Exception:
            return False, "Dropped file was not valid base64 data.", {}
        if not raw or len(raw) > MAX_DROP_BYTES:
            return False, "Dropped file is empty or exceeds the 10 MB limit.", {}
        safe_name = _safe_filename(name or "phone_file.jpg")
        suffix = Path(safe_name).suffix.lower()
        if suffix in BLOCKED_SUFFIXES:
            return False, f"Blocked executable file type ({suffix}) for safety.", {}
        folder = Path(dest_folder) if dest_folder else default_drop_folder()
        folder.mkdir(parents=True, exist_ok=True)
        root_resolved = folder.resolve()
        target = (folder / safe_name).resolve()
        if not target.is_relative_to(root_resolved):
            return False, "Invalid file path.", {}
        if target.exists():
            stem, ext = target.stem, target.suffix
            target = folder / f"{stem}_{time.strftime('%H%M%S')}{ext}"
        target.write_bytes(raw)
        return True, f"Saved {target.name} from your phone to {folder.name}.", {"path": str(target), "size": len(raw)}

    if url:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False, "Only http and https links can be dropped from your phone.", {}
        return True, f"Received link from your phone: {parsed.netloc}.", {"url": url, "text": text or url}

    if text:
        return True, "Received text from your phone.", {"text": text[:4000]}

    return False, "Nothing was attached to the phone drop.", {}


def make_pc_drop_payload(text="", url=""):
    """Build a safe PC -> phone WebSocket drop message."""
    clean_url = ""
    if url:
        parsed = urlparse(str(url).strip())
        if parsed.scheme in ("http", "https") and parsed.netloc:
            clean_url = str(url).strip()[:2000]
    clean_text = str(text or "").strip()[:4000]
    if not clean_text and not clean_url:
        return None
    if not clean_url and clean_text.startswith(("http://", "https://")) and " " not in clean_text:
        parsed = urlparse(clean_text)
        if parsed.netloc:
            clean_url = clean_text
    return {"type": "drop", "text": clean_text, "url": clean_url, "at": int(time.time())}
