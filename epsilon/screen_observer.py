"""Lightweight CPU live screen observer: UIA control stream + RAM frame-diff ring buffer.

Designed for 8 GB VRAM machines (0 MB VRAM, ~2 Hz CPU):
- Continuously caches visible interactive UI Automation controls of the active window with (x, y) bounds.
- Maintains a tiny 16x16 perceptual frame-diff grid + fresh RAM screenshot for zero-capture-delay vision
  and fast visual change verification after clicks/keystrokes (no blind 1-2 s sleeps).
- Automatically pauses during standby or fullscreen games.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import base64
import io
import logging
import re
import threading
import time

log = logging.getLogger("epsilon")

CLICKABLE_TYPES = frozenset({
    "ButtonControl", "HyperlinkControl", "TabItemControl", "MenuItemControl",
    "ListItemControl", "TreeItemControl", "CheckBoxControl", "RadioButtonControl",
    "SplitButtonControl", "ComboBoxControl", "ImageControl", "DataItemControl",
})
EDITABLE_TYPES = frozenset({"EditControl", "DocumentControl", "ComboBoxControl"})
CHROME_NOISE = frozenset({
    "home", "shorts", "subscriptions", "you", "history", "skip navigation", "guide",
    "back", "forward", "reload", "refresh", "close", "minimize", "maximize", "restore",
    "address and search bar", "search", "sign in", "notifications", "create", "menu",
    "new", "live", "watched", "cc", "hd", "4k", "system",
})
WINDOW_CHROME_CONTROLS = frozenset({
    "minimize", "maximize", "restore", "close", "system", "minimize window",
    "maximize window", "close window", "restore down",
})
# Windows UIA dialog & Explorer shell filtering constants (Freefall v0.3.0 uia.rs / winlist.rs)
DIALOG_CLASS = "#32770"
UIA_CLASS_NAME_PROP = 30012
UIA_WINDOW_IS_MODAL_PROP = 30077
UIA_IS_DIALOG_PROP = 30174
SHELL_WINDOW_CLASSES = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "#32769",
})
FOLDER_WINDOW_CLASSES = frozenset({"CabinetWClass", "ExploreWClass"})
_STOP_WORDS = frozenset({
    "the", "a", "an", "on", "in", "at", "to", "of", "for", "my", "this", "that", "these", "those", "some",
    "one", "please", "click", "press", "tap", "hit", "select", "open", "highlight",
    "show", "shown", "visible", "displayed", "me", "where", "is", "are", "screen", "window", "page", "current",
    "double", "right", "hover", "over", "point", "locate", "it", "there", "here",
})
_ORDINAL_MAP = {
    "first": 0, "1st": 0, "top": 0,
    "second": 1, "2nd": 1,
    "third": 2, "3rd": 2,
    "fourth": 3, "4th": 3,
    "fifth": 4, "5th": 4,
    "last": -1, "bottom": -1,
}
_GENERIC_VIDEO_RE = re.compile(
    r"\b(?:video|videos|thumbnail|thumbnails|clip|clips|watch|episode)\b", re.I
)
_GENERIC_LINK_RE = re.compile(
    r"\b(?:link|links|website|websites|result|results|article|articles|item|items|post|posts|story|stories|"
    r"product|products|listing|listings|card|cards|deal|deals|offer|offers|tile|tiles|option|options|"
    r"entry|entries|photo|photos|picture|pictures|image|images)\b",
    re.I,
)
_GENERIC_INPUT_RE = re.compile(
    r"\b(?:search\s*(?:bar|box|field|input)|input|text\s*(?:box|field)|address\s*bar|comment\s*box|message\s*box)\b", re.I
)
_GENERIC_BUTTON_RE = re.compile(r"\b(?:button|btn|icon|tab|menu|toggle|switch|checkbox)\b", re.I)
_ACTION_LEAD_RE = re.compile(
    r"^(?:(?:please|just|go ahead and|can you|could you)\s+)*"
    r"(?:(?:double|right)[- ]?)?(?:click(?:\s+on)?|tap(?:\s+on)?|press|hit|select|hover(?:\s+over)?|"
    r"point(?:\s+(?:me\s+)?to|\s+out)?|highlight|locate)\s+",
    re.I,
)
_AREA_PHRASE_RE = re.compile(
    r"\b(?:in|on|from)\s+(?:the\s+|my\s+|this\s+)?"
    r"(?:(?:youtube|amazon|shopee|google|spotify|current|open|browser)\s+)?"
    r"(?:(?P<right>sidebar|suggestion\s*bar|suggestions?|recommended\s*panel|right\s*(?:side|panel|column))|"
    r"(?P<left>left\s*(?:side|panel|sidebar|column|menu))|"
    r"(?P<top>top\s*(?:bar|menu|row|nav))|"
    r"(?P<bottom>bottom\s*(?:bar|panel|row))|"
    r"page|screen|window|tab|feed|list|site|store)\b",
    re.I,
)
_CONTEXT_BUTTON_RE = re.compile(
    r"^(?:the\s+)?(?P<control>play|pause|stop|like|follow|subscribe|share|save|download|edit|delete|close|open|more|options|menu|add|remove)\s*"
    r"(?:button|btn|icon)?\s+(?:on|for|next\s+to|beside|by|of|near)\s+(?:the\s+)?(?:song|track|video|item|row|file|card)?\s*(?:called\s+|named\s+|titled\s+)?(?P<anchor>.+)$",
    re.I,
)
_RELATIVE_RE = re.compile(
    r"\b(?P<dir>below|under|underneath|beneath|lower|down\s+from|above|over|higher|up\s+from|"
    r"to\s+the\s+left\s+of|left\s+of|to\s+the\s+right\s+of|right\s+of|next\s+to)\b",
    re.I,
)


@dataclass(frozen=True)
class VisibleWindow:
    hwnd: int
    app: str
    title: str
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class UIElement:
    """One observed visible control in screen pixel coordinates."""
    id: str
    name: str
    control_type: str
    rect: tuple[int, int, int, int]  # (left, top, right, bottom)
    center: tuple[int, int]
    clickable: bool = True
    editable: bool = False
    hwnd: int = 0
    value: str = ""
    enabled: bool = True
    is_password: bool = False
    automation_id: str = ""
    help_text: str = ""
    layer: str = ""         # "menu" | "dialog" | "popover" | ""
    dialog: str = ""        # title + text of enclosing dialog/alert (for safety checks on generic "OK"/"Yes" buttons)
    process_id: int = 0
    live: object = None     # cached IUIAutomationElement for instant zero-focus pattern calls

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def short_role(self) -> str:
        ct = (self.control_type or "").removesuffix("Control").lower()
        return {
            "edit": "field",
            "document": "field",
            "combobox": "combobox",
            "button": "button",
            "splitbutton": "button",
            "hyperlink": "link",
            "tabitem": "tab",
            "menuitem": "menuitem",
            "listitem": "item",
            "treeitem": "item",
            "dataitem": "item",
            "checkbox": "checkbox",
            "radiobutton": "radio",
            "slider": "slider",
            "image": "image",
        }.get(ct, ct or "control")


@dataclass
class FrameSnapshot:
    timestamp: float
    hwnd: int
    title: str
    region: dict
    grid: tuple[int, ...]
    image: object = None  # PIL.Image.Image kept in RAM
    seq: int = 0


class ChangeGate:
    """Freefall-style 96x60 grayscale mean-abs-diff gate with heartbeat (CPU, <1 ms)."""

    THUMB_SIZE = (96, 60)

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0):
        self.threshold = float(threshold)
        self.heartbeat_s = float(heartbeat_s)
        self.last_thumb = None
        self.last_kept_t: float | None = None

    @classmethod
    def thumbnail(cls, image):
        from PIL import Image
        return image.convert("L").resize(cls.THUMB_SIZE, Image.Resampling.BILINEAR)

    @staticmethod
    def diff_score(thumb_a, thumb_b) -> float:
        """Mean absolute pixel difference in 0..255."""
        if thumb_a is None or thumb_b is None:
            return 255.0
        from PIL import ImageChops, ImageStat
        return float(ImageStat.Stat(ImageChops.difference(thumb_a, thumb_b)).mean[0])

    def check(self, image, now: float | None = None) -> tuple[bool, bool, float]:
        """Returns `(keep, changed, score)`."""
        t = time.monotonic() if now is None else now
        th = self.thumbnail(image)
        score = self.diff_score(self.last_thumb, th)
        changed = score >= self.threshold
        heartbeat = self.last_kept_t is None or (t - self.last_kept_t) >= self.heartbeat_s
        keep = changed or heartbeat
        if keep:
            self.last_thumb = th
            self.last_kept_t = t
        return keep, changed, score


def is_dialog_node(*, control_type_id: int, class_name: str = "", is_dialog: bool = False,
                   is_modal: bool = False, depth: int = 0) -> bool:
    """True when a UIA node is an alert/dialog (UIA IsDialog, WindowIsModal, Win32 #32770, or nested Window)."""
    if is_dialog or is_modal:
        return True
    if control_type_id == 50032 and (class_name == DIALOG_CLASS or depth > 0):
        return True
    return False


def filter_explorer_windows(windows: list[tuple[int, str]]) -> list[int]:
    """Drops desktop/taskbar shell windows when a File Explorer folder window is present (Freefall winlist::ax_windows)."""
    has_folder = any(cls in FOLDER_WINDOW_CLASSES for _, cls in windows)
    return [
        hwnd for hwnd, cls in windows
        if not has_folder or (cls and cls not in SHELL_WINDOW_CLASSES)
    ]


def fit_image_long_edge(image, max_edge: int):
    """Scales `image` down proportionally until `max(width, height) <= max_edge` (prevents portrait coordinate drift)."""
    edge = max(1, int(max_edge))
    w, h = image.width, image.height
    if max(w, h) <= edge or w <= 0 or h <= 0:
        return image
    from PIL import Image
    if w >= h:
        new_w = edge
        new_h = max(1, round(h * edge / w))
    else:
        new_h = edge
        new_w = max(1, round(w * edge / h))
    return image.resize((new_w, new_h), Image.Resampling.LANCZOS)


def blackout_password_fields(image, elements: list[UIElement] | None, region: dict | None = None):
    """Paints solid black rectangles over every `is_password` UIA box on a copy of `image` before VLM encoding."""
    if image is None or not elements:
        return image
    pw_boxes = [e.rect for e in elements if getattr(e, "is_password", False)]
    if not pw_boxes:
        return image
    from PIL import ImageDraw
    reg = region or {}
    rx = int(reg.get("left", 0))
    ry = int(reg.get("top", 0))
    rw = max(1, int(reg.get("width", image.width)))
    rh = max(1, int(reg.get("height", image.height)))
    sx = image.width / float(rw)
    sy = image.height / float(rh)
    masked = image.copy()
    draw = ImageDraw.Draw(masked)
    pad = 2
    for left, top, right, bottom in pw_boxes:
        x1 = max(0, int((left - rx) * sx) - pad)
        y1 = max(0, int((top - ry) * sy) - pad)
        x2 = min(image.width, int((right - rx) * sx) + pad)
        y2 = min(image.height, int((bottom - ry) * sy) + pad)
        if x2 > x1 and y2 > y1:
            draw.rectangle((x1, y1, x2, y2), fill=(0, 0, 0))
    return masked


def format_element_table(elements: list[UIElement], region: dict | None = None, *,
                         space: str = "norm1000", limit: int = 80) -> list[str]:
    """Formats numbered accessibility elements (`#1 button "Play" @412,620`) for streaming VLM prompts.

    Never includes password values. Overlay-layer controls (open menus/dialogs) are prioritized first.
    """
    reg = region or {}
    rx = int(reg.get("left", 0))
    ry = int(reg.get("top", 0))
    rw = max(1, int(reg.get("width", 1920)))
    rh = max(1, int(reg.get("height", 1080)))
    lines: list[str] = []
    for elem in elements[:limit]:
        cx, cy = elem.center
        rel_x, rel_y = cx - rx, cy - ry
        if space == "norm1000":
            px = max(0, min(1000, round(rel_x * 1000 / rw)))
            py = max(0, min(1000, round(rel_y * 1000 / rh)))
        else:
            px, py = rel_x, rel_y
        safe_name = " ".join((elem.name or "").split())[:60].replace('"', "'")
        line = f"#{elem.id} {elem.short_role}"
        if safe_name:
            line += f' "{safe_name}"'
        if elem.value and not elem.is_password and elem.value != elem.name:
            safe_val = " ".join(elem.value.split())[:50].replace('"', "'")
            line += f' = "{safe_val}"'
        if not elem.enabled:
            line += " (disabled)"
        if elem.layer:
            line += f" (in open {elem.layer})"
        if elem.dialog and not elem.is_password:
            safe_dlg = " ".join(elem.dialog.split())[:60].replace('"', "'")
            line += f' [dialog: "{safe_dlg}"]'
        lines.append(f"{line} @{px},{py}")
    return lines


def verify_element_live(elem: UIElement, tolerance_px: int = 40) -> tuple[bool, object]:
    """Re-checks a cached element's live UIA state right before acting to catch stale targets."""
    live = elem.live
    if live is None:
        return False, "stale_target"
    try:
        if hasattr(live, "CurrentIsPassword") and bool(live.CurrentIsPassword):
            return False, "password_field_refused"
        if hasattr(live, "CurrentIsOffscreen") and bool(live.CurrentIsOffscreen):
            return False, "stale_target"
        if hasattr(live, "CurrentBoundingRectangle"):
            r = live.CurrentBoundingRectangle
            cx = int((r.left + r.right) / 2)
            cy = int((r.top + r.bottom) / 2)
            if abs(cx - elem.center[0]) > tolerance_px or abs(cy - elem.center[1]) > tolerance_px:
                return False, "stale_target"
        if hasattr(live, "CurrentName"):
            cur_name = (live.CurrentName or "").strip()
            if elem.name and cur_name and cur_name[:40].lower() != elem.name[:40].lower():
                return False, "stale_target"
        return True, live
    except Exception:
        return False, "stale_target"


def inspect_region_b64(image, box: tuple[int, int, int, int], *, max_edge: int = 640) -> tuple[str, tuple[int, int, int, int]] | None:
    """Crops `(left, top, right, bottom)` from a PIL frame and zooms up to 4x for crisp VLM inspection."""
    if image is None:
        return None
    from PIL import Image
    left = max(0, int(box[0]))
    top = max(0, int(box[1]))
    right = min(image.width, int(box[2]))
    bottom = min(image.height, int(box[3]))
    if right <= left + 4 or bottom <= top + 4:
        return None
    crop = image.crop((left, top, right, bottom))
    scale = min(4.0, max_edge / max(crop.width, crop.height, 1))
    if scale > 1.0:
        crop = crop.resize((max(1, int(crop.width * scale)), max(1, int(crop.height * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    crop.convert("RGB").save(buf, format="JPEG", quality=82)
    return base64.b64encode(buf.getvalue()).decode("ascii"), (left, top, right, bottom)


def compute_grid(image, size: int = 16) -> tuple[int, ...]:
    """Fast 16x16 grayscale thumbnail tuple for sub-millisecond frame-diff checks."""
    small = image.convert("L").resize((size, size))
    return tuple(small.tobytes())


def frame_diff(grid_a: tuple[int, ...] | None, grid_b: tuple[int, ...] | None) -> float:
    """Normalized mean absolute pixel difference in [0.0, 1.0]."""
    if not grid_a or not grid_b or len(grid_a) != len(grid_b):
        return 1.0
    total = sum(abs(a - b) for a, b in zip(grid_a, grid_b, strict=False))
    return total / (255.0 * len(grid_a))


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) > 1 or t.isdigit()]


def _extract_ordinal(query: str) -> int | None:
    low = (query or "").lower()
    for word, idx in _ORDINAL_MAP.items():
        if re.search(rf"\b{re.escape(word)}\b", low):
            return idx
    return None


def _is_generic_video_query(query: str, content_tokens: set[str]) -> bool:
    if not _GENERIC_VIDEO_RE.search(query or ""):
        return False
    # True when the user asked for "a video / one of the recommended videos in the sidebar" rather than a named title.
    generic_words = {"video", "videos", "thumbnail", "thumbnails", "clip", "clips", "youtube", "recommended",
                     "recommendation", "recommendations", "suggestion", "suggestions", "sidebar", "bar", "panel",
                     "feed", "list", "any", "other", "another", "below", "above", "next", "first", "second",
                     "third", "fourth", "fifth", "last", "top", "bottom", "left", "right", "1st", "2nd", "3rd"}
    return not (content_tokens - generic_words)


def _is_generic_link_query(query: str, content_tokens: set[str]) -> bool:
    if not _GENERIC_LINK_RE.search(query or ""):
        return False
    generic_words = {
        "link", "links", "website", "websites", "result", "results", "article", "articles",
        "item", "items", "post", "posts", "story", "stories", "product", "products",
        "listing", "listings", "card", "cards", "deal", "deals", "offer", "offers",
        "tile", "tiles", "option", "options", "entry", "entries", "photo", "photos",
        "picture", "pictures", "image", "images", "browser", "search", "amazon", "shopee",
        "lazada", "ebay", "google", "youtube", "reddit", "wikipedia", "site", "store", "shop",
        "shown", "visible", "displayed", "any", "other", "another", "below", "above",
        "first", "second", "third", "fourth", "fifth", "last", "top", "bottom",
        "1st", "2nd", "3rd", "one", "of", "these", "those", "here",
    }
    return not (content_tokens - generic_words)


def clean_target_query(query: str) -> tuple[str, str]:
    """Strips planner verbs ('Click on ...') and extracts optional spatial area ('right'|'left'|'top'|'bottom'|'')."""
    text = " ".join((query or "").strip().split())
    text = _ACTION_LEAD_RE.sub("", text).strip(" .!?")
    area = ""
    for m in _AREA_PHRASE_RE.finditer(text):
        for key in ("right", "left", "top", "bottom"):
            if m.group(key):
                area = key
                break
    cleaned = _AREA_PHRASE_RE.sub(" ", text)
    cleaned = " ".join(cleaned.split()).strip(" .!?")
    return cleaned or text, area


def parse_relative_direction(query: str) -> str:
    """Returns 'below' | 'above' | 'left' | 'right' | '' when query steers relative to the last target."""
    m = _RELATIVE_RE.search(query or "")
    if not m:
        return ""
    word = m.group("dir").lower()
    if any(k in word for k in ("below", "under", "beneath", "lower", "down")):
        return "below"
    if any(k in word for k in ("above", "over", "higher", "up")):
        return "above"
    if "left" in word:
        return "left"
    return "right"


def find_relative_element(direction: str, anchor_box: tuple[int, int, int, int],
                          elements: list[UIElement], query: str = "") -> UIElement | None:
    """Finds the closest interactive element below/above/left/right of `anchor_box` (live steering)."""
    if not direction or not anchor_box or not elements:
        return None
    ax1, ay1, ax2, ay2 = anchor_box
    acx, acy = (ax1 + ax2) / 2.0, (ay1 + ay2) / 2.0
    wants_video = bool(_GENERIC_VIDEO_RE.search(query or ""))
    candidates: list[tuple[float, UIElement]] = []
    for elem in elements:
        if elem.name.lower() in CHROME_NOISE or elem.width < 24 or elem.height < 14:
            continue
        if wants_video and (elem.width < 80 or elem.control_type not in ("HyperlinkControl", "ListItemControl", "ImageControl")):
            continue
        cx, cy = elem.center
        dx, dy = cx - acx, cy - acy
        if direction == "below" and dy > max(12, (ay2 - ay1) * 0.35) and abs(dx) < max(360, (ax2 - ax1) * 2.0):
            candidates.append((dy + abs(dx) * 0.6, elem))
        elif direction == "above" and dy < -max(12, (ay2 - ay1) * 0.35) and abs(dx) < max(360, (ax2 - ax1) * 2.0):
            candidates.append((-dy + abs(dx) * 0.6, elem))
        elif direction == "right" and dx > max(12, (ax2 - ax1) * 0.35) and abs(dy) < max(200, (ay2 - ay1) * 2.0):
            candidates.append((dx + abs(dy) * 0.6, elem))
        elif direction == "left" and dx < -max(12, (ax2 - ax1) * 0.35) and abs(dy) < max(200, (ay2 - ay1) * 2.0):
            candidates.append((-dx + abs(dy) * 0.6, elem))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


def _match_contextual_button(query: str, elements: list[UIElement]) -> list[tuple[float, UIElement]]:
    """Handles 'play button on Rap God' / 'close button on Settings' across Spotify, Discord, VS Code, etc."""
    m = _CONTEXT_BUTTON_RE.match(query.strip())
    if not m:
        return []
    ctrl_word = m.group("control").lower()
    anchor_q = m.group("anchor").strip(" .!?")
    anchor_tokens = set(_tokens(anchor_q)) - _STOP_WORDS
    if not anchor_tokens:
        return []
    # 1. Direct combined control name (Spotify exposes "Play Rap God by Eminem" directly!)
    direct = []
    for elem in elements:
        nlow = elem.name.lower()
        ntoks = set(_tokens(nlow))
        if ctrl_word in nlow and (anchor_tokens <= ntoks or anchor_q.lower() in nlow):
            bonus = 0.08 if elem.control_type in ("ButtonControl", "SplitButtonControl") else 0.0
            direct.append((0.94 + bonus, elem))
    if direct:
        direct.sort(key=lambda p: -p[0])
        return direct
    # 2. Spatial row association: locate anchor element (e.g. "Rap God"), then find nearest matching button in same row!
    anchors = match_elements(anchor_q, elements, min_score=0.55)
    if not anchors:
        return []
    anchor = anchors[0][1]
    row_buttons = []
    for elem in elements:
        if elem is anchor:
            continue
        if ctrl_word not in elem.name.lower():
            continue
        if abs(elem.center[1] - anchor.center[1]) <= max(52, anchor.height + 24):
            dist = abs(elem.center[0] - anchor.center[0])
            row_buttons.append((max(0.75, 0.92 - dist / 4000.0), elem))
    if row_buttons:
        row_buttons.sort(key=lambda p: -p[0])
        return row_buttons
    return []


def score_element(query: str, elem: UIElement) -> float:
    """Scores how well `elem` matches a natural-language UI target description (0.0..1.0)."""
    q_low = (query or "").strip().lower()
    name_low = (elem.name or "").strip().lower()
    if not q_low or not name_low:
        return 0.0

    raw_q_tokens = set(_tokens(q_low))
    content_q = raw_q_tokens - _STOP_WORDS - set(_ORDINAL_MAP.keys()) - {"button", "btn", "icon", "link", "tab", "box", "field", "menu"}
    name_tokens = set(_tokens(name_low))
    ctype = elem.control_type or ""

    # 0. Exact control name match always wins (e.g. "Clip 1", "Track 2", "Export", "Play")
    cleaned_q = re.sub(r"\b(?:the|a|an|button|btn|icon|link|tab|menu|box|field|item|option)\b", " ", q_low)
    cleaned_q = " ".join(cleaned_q.split())
    if cleaned_q and name_low == cleaned_q:
        return 0.98

    # 1. Generic "click a video / first video thumbnail" -> pick real content video links, skip chrome nav.
    if _is_generic_video_query(q_low, raw_q_tokens - _STOP_WORDS):
        if name_low in CHROME_NOISE or len(name_low) < 8:
            return 0.0
        if ctype in ("HyperlinkControl", "ListItemControl", "ImageControl") and elem.width >= 90 and elem.height >= 22:
            # Prefer real multi-word titles inside the viewport body (below browser chrome ~120 px)
            body_bonus = 0.14 if elem.center[1] >= 120 else 0.0
            title_bonus = 0.12 if len(name_tokens) >= 3 else 0.04
            size_bonus = 0.08 if elem.area >= 4000 else 0.0
            return min(0.95, 0.56 + body_bonus + title_bonus + size_bonus)
        return 0.0

    # 2. Generic "first result / second link / one of these products" -> content links/product cards below chrome.
    if _is_generic_link_query(q_low, raw_q_tokens - _STOP_WORDS):
        if name_low in CHROME_NOISE or len(name_low) < 5:
            return 0.0
        if ctype == "HyperlinkControl" and elem.center[1] >= 120:
            body_bonus = 0.08 if (elem.center[1] >= 180 and elem.area >= 3000) else 0.0
            return min(0.92, (0.72 if len(name_tokens) >= 2 else 0.55) + body_bonus)
        if ctype in ("ImageControl", "ListItemControl") and elem.width >= 60 and elem.height >= 24 and elem.center[1] >= 150:
            return 0.74 if elem.area >= 5000 else 0.62
        return 0.0

    # 3. Generic input / search box queries.
    if _GENERIC_INPUT_RE.search(q_low) and elem.editable:
        if "search" in q_low and "search" in name_low:
            return 0.94
        if "address" in q_low and ("address" in name_low or "url" in name_low):
            return 0.94
        if not content_q or content_q <= {"search", "bar", "input", "text", "address", "comment"}:
            return 0.78 if "search" in name_low or ctype == "EditControl" else 0.62

    # 4. Partial / token name matching.
    score = 0.0
    if cleaned_q and len(cleaned_q) >= 3 and cleaned_q in name_low:
        ratio = len(cleaned_q) / max(len(name_low), 1)
        score = 0.76 + 0.18 * min(1.0, ratio)
    elif content_q and name_tokens:
        overlap = content_q & name_tokens
        if overlap:
            recall = len(overlap) / len(content_q)
            precision = len(overlap) / max(len(name_tokens), 1)
            score = 0.45 * recall + 0.25 * recall + 0.15 * precision
        else:
            # Substring token fallback (e.g. "settings" vs "setting", "sub" vs "subscribe")
            partial = sum(1 for qt in content_q if len(qt) >= 3 and any(qt in nt or nt in qt for nt in name_tokens))
            if partial:
                score = 0.52 * (partial / len(content_q))

    if score <= 0.0:
        return 0.0

    # Type affinity bonuses
    if "button" in q_low and ctype in ("ButtonControl", "SplitButtonControl"):
        score += 0.08
    elif "tab" in q_low and ctype == "TabItemControl":
        score += 0.10
    elif "link" in q_low and ctype == "HyperlinkControl":
        score += 0.08
    elif "menu" in q_low and ctype == "MenuItemControl":
        score += 0.08
    elif elem.clickable and not _GENERIC_INPUT_RE.search(q_low):
        score += 0.04
    elif elem.editable and _GENERIC_INPUT_RE.search(q_low):
        score += 0.10

    return min(1.0, score)


def match_elements(query: str, elements: list[UIElement], *, min_score: float = 0.45,
                   window_rect: tuple[int, int, int, int] | None = None) -> list[tuple[float, UIElement]]:
    """Ranks visible controls against `query`, honoring contextual buttons, spatial areas, and ordinals."""
    cleaned, area = clean_target_query(query)
    # 1. Contextual button ("play button on Rap God", "close button on Settings")
    contextual = _match_contextual_button(cleaned, elements)
    if contextual:
        return contextual

    # Optional spatial area filter ("in the YouTube sidebar" -> right side of window)
    pool_elems = elements
    if area and window_rect and (window_rect[2] - window_rect[0]) > 200:
        wx1, wy1, wx2, wy2 = window_rect
        ww, wh = wx2 - wx1, wy2 - wy1
        if area == "right":
            filtered = [e for e in elements if e.center[0] >= wx1 + ww * 0.52]
        elif area == "left":
            filtered = [e for e in elements if e.center[0] <= wx1 + ww * 0.48]
        elif area == "top":
            filtered = [e for e in elements if e.center[1] <= wy1 + wh * 0.35]
        elif area == "bottom":
            filtered = [e for e in elements if e.center[1] >= wy1 + wh * 0.65]
        else:
            filtered = []
        if filtered:
            pool_elems = filtered

    scored: list[tuple[float, UIElement]] = []
    for elem in pool_elems:
        s = score_element(cleaned, elem)
        if s >= min_score:
            scored.append((s, elem))
    if not scored and pool_elems is not elements:
        for elem in elements:
            s = score_element(cleaned, elem)
            if s >= min_score:
                scored.append((s, elem))
    if not scored:
        return []

    low = cleaned.lower()
    ordinal = _extract_ordinal(low)
    if ordinal is not None and len(scored) > 1:
        top_score = max(s for s, _ in scored)
        pool = [item for item in scored if item[0] >= top_score - 0.20]
        if "left" in low:
            pool.sort(key=lambda pair: (pair[1].center[0], pair[1].center[1]))
        elif "right" in low:
            pool.sort(key=lambda pair: (-pair[1].center[0], pair[1].center[1]))
        else:
            pool.sort(key=lambda pair: (pair[1].center[1] // 40, pair[1].center[0]))
        try:
            chosen = pool[ordinal]
            rest = [p for p in scored if p[1] is not chosen[1]]
            rest.sort(key=lambda pair: (-pair[0], pair[1].center[1], pair[1].center[0]))
            return [chosen] + rest
        except IndexError:
            pass

    if "left" in low or area == "left":
        scored.sort(key=lambda pair: (-round(pair[0], 1), pair[1].center[0]))
    elif "right" in low or area == "right":
        scored.sort(key=lambda pair: (-round(pair[0], 1), -pair[1].center[0]))
    else:
        scored.sort(key=lambda pair: (-pair[0], pair[1].center[1], pair[1].center[0]))
    return scored


def _grab_monitor_image(hwnd=None):
    """Captures the monitor containing `hwnd` via mss as (PIL Image, region dict)."""
    import mss
    from PIL import Image
    from . import vision

    with mss.MSS() as sct:
        region = dict(vision._monitor_for(sct, hwnd))
        shot = sct.grab({k: region[k] for k in ("left", "top", "width", "height")})
        image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return image, region


_UIA_TYPE_NAMES = {
    50000: "ButtonControl",
    50001: "CalendarControl",
    50002: "CheckBoxControl",
    50003: "ComboBoxControl",
    50004: "EditControl",
    50005: "HyperlinkControl",
    50006: "ImageControl",
    50007: "ListItemControl",
    50008: "ListControl",
    50009: "MenuControl",
    50010: "MenuBarControl",
    50011: "MenuItemControl",
    50013: "RadioButtonControl",
    50015: "SliderControl",
    50016: "SpinnerControl",
    50018: "TabControl",
    50019: "TabItemControl",
    50020: "TextControl",
    50021: "ToolBarControl",
    50023: "TreeControl",
    50024: "TreeItemControl",
    50028: "DataItemControl",
    50030: "DocumentControl",
    50031: "SplitButtonControl",
    50032: "WindowControl",
}


def _cached_uia_elements(hwnd: int, max_elements: int = 220, budget_s: float = 0.80,
                         include_chrome: bool = False) -> list[UIElement] | None:
    """Single-call COM `ElementFromHandleBuildCache` (`TreeScope_Subtree`) — 10-30x faster than WalkControl.

    Returns None when COM/comtypes cache build is unavailable so caller cleanly falls back to `_walk_window_elements`.
    Strictly never reads values of `IsPassword` fields or any descendant under a password field.
    """
    try:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        uia = comtypes.client.CreateObject(
            "{ff48dba4-60ef-4201-aa87-54103eef594e}",  # CLSID_CUIAutomation
            interface=uia_mod.IUIAutomation,
        )
        cache = uia.CreateCacheRequest()
        for prop_id in (
            uia_mod.UIA_ControlTypePropertyId,
            uia_mod.UIA_NamePropertyId,
            uia_mod.UIA_BoundingRectanglePropertyId,
            uia_mod.UIA_IsEnabledPropertyId,
            uia_mod.UIA_IsOffscreenPropertyId,
            uia_mod.UIA_IsPasswordPropertyId,
            uia_mod.UIA_AutomationIdPropertyId,
            uia_mod.UIA_HelpTextPropertyId,
            uia_mod.UIA_ProcessIdPropertyId,
        ):
            cache.AddProperty(prop_id)
        # Optional dialog properties (older Windows builds may reject IsDialog; ignore gracefully).
        for dlg_prop_id in (UIA_CLASS_NAME_PROP, UIA_WINDOW_IS_MODAL_PROP, UIA_IS_DIALOG_PROP):
            try:
                cache.AddProperty(dlg_prop_id)
            except Exception:
                pass
        cache.TreeScope = uia_mod.TreeScope_Subtree
        cache.TreeFilter = uia.ControlViewCondition
        root = uia.ElementFromHandleBuildCache(int(hwnd), cache)
    except Exception:
        return None
    if root is None:
        return []

    def _cached_bool(node, prop_id: int) -> bool:
        try:
            return bool(node.GetCachedPropertyValue(prop_id))
        except Exception:
            return False

    def _cached_str(node, prop_id: int) -> str:
        try:
            val = node.GetCachedPropertyValue(prop_id)
            return str(val or "")
        except Exception:
            return ""

    def _collect_dialog_text(node, max_parts: int = 6, max_chars: int = 180) -> str:
        """Collects non-password title + static TextControl lines inside a dialog node (Freefall uia.rs)."""
        parts: list[str] = []
        seen: set[str] = set()

        def _walk_text(cur, d: int) -> None:
            if d > 5 or len(parts) >= max_parts:
                return
            try:
                if bool(cur.CachedIsPassword):
                    return
                ct = int(cur.CachedControlType or 0)
                nm = " ".join(str(cur.CachedName or "").split())
                if nm and (d == 0 or ct == 50020):  # root dialog name or TextControl
                    low = nm.lower()
                    if low not in seen:
                        seen.add(low)
                        parts.append(nm[:90])
                kids = cur.GetCachedChildren()
                if kids is not None:
                    for idx in range(min(int(kids.Length or 0), 24)):
                        ch = kids.GetElement(idx)
                        if ch is not None:
                            _walk_text(ch, d + 1)
            except Exception:
                return

        _walk_text(node, 0)
        return " ".join(parts)[:max_chars].strip()

    deadline = time.monotonic() + budget_s
    overlay_elems: list[UIElement] = []
    body_elems: list[UIElement] = []
    chrome_elems: list[UIElement] = []
    seen_rects: set[tuple[str, int, int]] = set()
    visited = 0
    max_nodes = 4500
    chrome_cap = 50
    try:
        rr = root.CachedBoundingRectangle
        win_top = int(rr.top)
    except Exception:
        win_top = 0

    def _visit(node, depth: int, under_password: bool, layer: str, dialog_text: str) -> None:
        nonlocal visited
        if visited >= max_nodes or depth > 32 or time.monotonic() >= deadline:
            return
        # Never let top-bar/sidebar chrome starve the main webpage or app body!
        if len(overlay_elems) + len(body_elems) >= max_elements:
            return
        visited += 1
        try:
            ct_id = int(node.CachedControlType or 0)
            is_pw = bool(node.CachedIsPassword)
            pw_scope = under_password or is_pw
            ctype = _UIA_TYPE_NAMES.get(ct_id, "")
            cls_name = _cached_str(node, UIA_CLASS_NAME_PROP)
            dlg_flag = is_dialog_node(
                control_type_id=ct_id,
                class_name=cls_name,
                is_dialog=_cached_bool(node, UIA_IS_DIALOG_PROP),
                is_modal=_cached_bool(node, UIA_WINDOW_IS_MODAL_PROP),
                depth=depth,
            )
            next_layer = layer
            next_dialog = dialog_text
            if ct_id == 50009:  # MenuControl
                next_layer = "menu"
            elif not pw_scope and dlg_flag:
                next_layer = "dialog"
                if not next_dialog:
                    next_dialog = _collect_dialog_text(node)

            offscreen = bool(node.CachedIsOffscreen)
            enabled = bool(node.CachedIsEnabled)
            if not offscreen and enabled and ctype:
                name = (node.CachedName or "").strip()
                if (name or ctype in EDITABLE_TYPES) and (include_chrome or name.lower() not in WINDOW_CHROME_CONTROLS):
                    r = node.CachedBoundingRectangle
                    left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
                    w, h = right - left, bottom - top
                    if 6 <= w <= 3800 and 6 <= h <= 2200:
                        cx, cy = (left + right) // 2, (top + bottom) // 2
                        is_header_chrome = (not next_layer) and (cy < win_top + 110) and (ctype not in EDITABLE_TYPES)
                        if is_header_chrome and len(chrome_elems) >= chrome_cap:
                            dedup_key = None
                        else:
                            dedup_key = (name[:48].lower(), cx // 8, cy // 8)
                        if dedup_key is not None and dedup_key not in seen_rects:
                            seen_rects.add(dedup_key)
                            val = ""
                            if not pw_scope and ctype in EDITABLE_TYPES:
                                try:
                                    vp = node.GetCurrentPatternAs(
                                        uia_mod.UIA_ValuePatternId, uia_mod.IUIAutomationValuePattern
                                    )
                                    if vp:
                                        val = str(vp.CurrentValue or "")[:80]
                                except Exception:
                                    pass
                            item = UIElement(
                                id="0",
                                name=name[:160] or ctype.removesuffix("Control"),
                                control_type=ctype,
                                rect=(left, top, right, bottom),
                                center=(cx, cy),
                                clickable=(ctype in CLICKABLE_TYPES or bool(name)),
                                editable=(ctype in EDITABLE_TYPES and not pw_scope),
                                hwnd=hwnd,
                                value="" if pw_scope else val,
                                enabled=enabled,
                                is_password=pw_scope,
                                automation_id=(node.CachedAutomationId or "")[:80],
                                help_text=(node.CachedHelpText or "")[:120],
                                layer=next_layer,
                                dialog="" if pw_scope else next_dialog,
                                process_id=int(node.CachedProcessId or 0),
                                live=node,
                            )
                            if next_layer:
                                overlay_elems.append(item)
                            elif is_header_chrome:
                                chrome_elems.append(item)
                            else:
                                body_elems.append(item)

            children = node.GetCachedChildren()
            if children is not None:
                count = int(children.Length or 0)
                for i in range(count):
                    if visited >= max_nodes or time.monotonic() >= deadline:
                        break
                    child = children.GetElement(i)
                    if child is not None:
                        _visit(child, depth + 1, pw_scope, next_layer, next_dialog)
        except Exception:
            return

    _visit(root, 0, False, "", "")
    # Prioritize open menus/dialogs -> main viewport body controls -> header/tab chrome!
    ordered = (overlay_elems + body_elems + chrome_elems)[:max_elements]
    # Assign 1-based sequential #N ids with overlay elements (menus/dialogs) first!
    return [
        UIElement(
            id=str(idx),
            name=e.name,
            control_type=e.control_type,
            rect=e.rect,
            center=e.center,
            clickable=e.clickable,
            editable=e.editable,
            hwnd=e.hwnd,
            value=e.value,
            enabled=e.enabled,
            is_password=e.is_password,
            automation_id=e.automation_id,
            help_text=e.help_text,
            layer=e.layer,
            dialog=e.dialog,
            process_id=e.process_id,
            live=e.live,
        )
        for idx, e in enumerate(ordered, 1)
    ]


def _walk_window_elements(hwnd: int, max_elements: int = 220, budget_s: float = 0.85,
                          include_chrome: bool = False) -> list[UIElement]:
    """Collects visible named UIA controls of `hwnd`: fast single-call COM cache first, WalkControl fallback."""
    cached = _cached_uia_elements(hwnd, max_elements=max(max_elements, 220), budget_s=budget_s,
                                  include_chrome=include_chrome)
    if cached is not None:
        return cached[:max_elements]
    import uiautomation as auto

    root = auto.ControlFromHandle(hwnd)
    if root is None:
        return []
    elements: list[UIElement] = []
    seen_rects: set[tuple[str, int, int]] = set()
    deadline = time.monotonic() + budget_s
    for ctrl, _ in auto.WalkControl(root, maxDepth=20):
        if time.monotonic() >= deadline or len(elements) >= max_elements:
            break
        try:
            if ctrl.IsOffscreen or not ctrl.IsEnabled:
                continue
            name = (ctrl.Name or "").strip()
            ctype = ctrl.ControlTypeName or ""
            is_pw = bool(getattr(ctrl, "IsPassword", False))
            if not name and ctype not in EDITABLE_TYPES:
                continue
            if not include_chrome and name.lower() in WINDOW_CHROME_CONTROLS:
                continue
            rect_obj = ctrl.BoundingRectangle
            left, top, right, bottom = int(rect_obj.left), int(rect_obj.top), int(rect_obj.right), int(rect_obj.bottom)
            w, h = right - left, bottom - top
            if w < 6 or h < 6 or w > 3800 or h > 2200:
                continue
            cx, cy = (left + right) // 2, (top + bottom) // 2
            dedup_key = (name[:48].lower(), cx // 8, cy // 8)
            if dedup_key in seen_rects:
                continue
            seen_rects.add(dedup_key)
            clickable = ctype in CLICKABLE_TYPES or bool(name)
            editable = ctype in EDITABLE_TYPES and not is_pw
            elements.append(UIElement(
                id=str(len(elements) + 1),
                name=name[:160] or ctype.removesuffix("Control"),
                control_type=ctype,
                rect=(left, top, right, bottom),
                center=(cx, cy),
                clickable=clickable,
                editable=editable,
                hwnd=hwnd,
                is_password=is_pw,
                live=ctrl,
            ))
        except Exception:
            continue
    return elements


def enumerate_visible_windows(limit: int = 8) -> list[VisibleWindow]:
    """Returns visible, non-minimized top-level application windows in z-order (front-to-back)."""
    try:
        import psutil
        import win32gui
        import win32process
        from . import desktop
    except ImportError:
        return []
    found: list[VisibleWindow] = []

    def _collect(hwnd, _):
        if len(found) >= limit or not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title or title in desktop.IGNORED_WINDOW_TITLES or title in ("Epsilon", "Epsilon HUD", "Epsilon Annotator", "Program Manager"):
            return True
        if win32gui.GetWindow(hwnd, 4):  # skip owned popups
            return True
        try:
            if win32gui.GetClassName(hwnd) in SHELL_WINDOW_CLASSES:
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right - left < 120 or bottom - top < 80:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            app = psutil.Process(pid).name()
            if app.lower() in ("textinputhost.exe", "applicationframehost.exe", ""):
                return True
            found.append(VisibleWindow(hwnd=hwnd, app=app, title=title[:120], rect=(left, top, right, bottom)))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_collect, None)
    except Exception:
        pass
    return found


class ScreenObserver:
    """Continuous ~2 Hz CPU screen observer (UIA tree cache + RAM frame-diff stream)."""

    def __init__(self, hz: float = 2.0, suppress_check=None):
        self.hz = max(0.5, min(5.0, float(hz)))
        self._suppress_check = suppress_check
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None
        self._frame: FrameSnapshot | None = None
        self._ring: deque[FrameSnapshot] = deque(maxlen=4)
        self._frame_seq: int = 0
        self._gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
        self._frame_event = threading.Event()
        self._elements: list[UIElement] = []
        self._elements_hwnd: int = 0
        self._elements_at: float = 0.0
        self._last_uia_grid: tuple[int, ...] | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> "ScreenObserver":
        if self.running:
            return self
        self._stop.clear()
        self._paused.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="epsilon-screen-observer")
        self._thread.start()
        return self

    def pause(self):
        self._paused.set()

    def resume(self):
        self._paused.clear()

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def latest_frame(self) -> FrameSnapshot | None:
        with self._lock:
            return self._frame

    def recent_frames(self, n: int = 1) -> list[FrameSnapshot]:
        with self._lock:
            if not self._ring:
                return [self._frame] if self._frame is not None else []
            return list(self._ring)[-max(1, int(n)):]

    def get_element_by_num(self, num: int, hwnd: int | None = None) -> UIElement | None:
        """Retrieves cached element `#num` by its 1-based table id."""
        key = str(int(num))
        for elem in self.cached_elements(hwnd, max_age=5.0):
            if elem.id == key:
                return elem
        return None

    def inspect_region(self, x: int, y: int, w: int, h: int, *, max_edge: int = 640) -> tuple[str, tuple[int, int, int, int]] | None:
        """Crops and zooms up to 4x from the newest RAM frame (Freefall `inspect X Y W H`)."""
        snap = self.latest_frame()
        if snap is None or snap.image is None:
            return None
        return inspect_region_b64(snap.image, (x, y, x + max(1, w), y + max(1, h)), max_edge=max_edge)

    def wait_change_after(self, since_t: float, timeout: float = 1.0, checkpoint=None) -> FrameSnapshot | None:
        """Waits for a ChangeGate-accepted frame captured after `since_t`."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            if checkpoint is not None:
                checkpoint()
            with self._lock:
                if self._frame is not None and self._frame.timestamp > since_t:
                    return self._frame
            self._frame_event.wait(timeout=min(0.05, max(0.01, deadline - time.monotonic())))
            self._frame_event.clear()
        return None

    def cached_elements(self, hwnd: int | None = None, max_age: float = 3.0) -> list[UIElement]:
        with self._lock:
            if not self._elements:
                return []
            if time.monotonic() - self._elements_at > max_age:
                return []
            if hwnd is not None and self._elements_hwnd != hwnd:
                return []
            return list(self._elements)

    def update_snapshot(self, hwnd: int, elements: list[UIElement], frame: FrameSnapshot | None = None):
        """Injects or updates cached state (also used by headless unit tests)."""
        with self._lock:
            self._elements = list(elements)
            self._elements_hwnd = hwnd
            self._elements_at = time.monotonic()
            if frame is not None:
                self._frame_seq += 1
                if not frame.seq:
                    frame.seq = self._frame_seq
                self._frame = frame
                self._ring.append(frame)
                self._frame_event.set()
                self._last_uia_grid = frame.grid

    def refresh_now(self, hwnd: int | None = None, budget_s: float = 0.75) -> list[UIElement]:
        """Synchronously refreshes UIA elements for `hwnd` (or current target window)."""
        from . import desktop
        target = hwnd or desktop._get_target_app_window()
        if not target:
            return []
        try:
            import uiautomation as auto
            with auto.UIAutomationInitializerInThread():
                elements = _walk_window_elements(target, budget_s=budget_s)
        except Exception as exc:
            log.debug("ScreenObserver refresh_now failed: %s", exc)
            return self.cached_elements(target, max_age=10.0)
        with self._lock:
            self._elements = elements
            self._elements_hwnd = target
            self._elements_at = time.monotonic()
            if self._frame is not None and self._frame.hwnd == target:
                self._last_uia_grid = self._frame.grid
        return list(elements)

    def find_element(self, query: str, hwnd: int | None = None, *, min_score: float = 0.45,
                     allow_refresh: bool = True, search_all_windows: bool = False) -> tuple[UIElement | None, float]:
        """Instant semantic control lookup against the live UIA stream (optionally across visible windows)."""
        window_rect = None
        if hwnd:
            try:
                import win32gui
                window_rect = tuple(int(v) for v in win32gui.GetWindowRect(hwnd))
            except Exception:
                window_rect = None
        elements = self.cached_elements(hwnd, max_age=2.5)
        if not elements and allow_refresh:
            elements = self.refresh_now(hwnd)
        matches = match_elements(query, elements, min_score=min_score, window_rect=window_rect)
        if not matches and allow_refresh and (len(elements) < 15 or (time.monotonic() - self._elements_at > 0.5)):
            elements = self.refresh_now(hwnd)
            matches = match_elements(query, elements, min_score=min_score, window_rect=window_rect)
        if matches:
            return matches[0][1], matches[0][0]
        # Universal screen-wide fallback: check other visible non-minimized windows on screen (e.g. split-screen Spotify),
        # but skip unrelated background windows when the user clearly asked about the current page ("these products/links").
        q_toks = set(_tokens(query)) - _STOP_WORDS
        page_scoped = (
            _is_generic_link_query(query, q_toks)
            or _is_generic_video_query(query, q_toks)
            or bool(re.search(r"\b(?:this\s+page|these|those|shown|here)\b", query or "", re.I))
        )
        if search_all_windows and allow_refresh and not page_scoped:
            for win in enumerate_visible_windows(limit=4):
                if win.hwnd == hwnd:
                    continue
                try:
                    import uiautomation as auto
                    with auto.UIAutomationInitializerInThread():
                        other_elems = _walk_window_elements(win.hwnd, max_elements=60, budget_s=0.35)
                except Exception:
                    continue
                other_matches = match_elements(query, other_elems, min_score=max(min_score, 0.62), window_rect=win.rect)
                if other_matches:
                    return other_matches[0][1], other_matches[0][0]
        return None, 0.0

    def capture_grid(self, region: dict | None = None, hwnd: int | None = None) -> tuple[int, ...] | None:
        """Captures a tiny 16x16 grayscale diff grid for fast before/after action verification."""
        try:
            import mss
            from PIL import Image
            if region:
                with mss.MSS() as sct:
                    shot = sct.grab({k: int(region[k]) for k in ("left", "top", "width", "height")})
                    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                return compute_grid(img)
            img, _ = _grab_monitor_image(hwnd)
            return compute_grid(img)
        except Exception:
            return None

    def wait_for_change(self, before_grid: tuple[int, ...] | None, *, region: dict | None = None,
                        hwnd: int | None = None, timeout: float = 0.65, threshold: float = 0.012,
                        poll_s: float = 0.04, checkpoint=None) -> tuple[bool, float]:
        """Polls pixel-diff until the screen visibly updates (typically 60-150 ms) or timeout expires."""
        if not before_grid:
            time.sleep(min(0.15, timeout))
            return False, 0.0
        deadline = time.monotonic() + max(0.05, float(timeout))
        best = 0.0
        while time.monotonic() < deadline:
            if checkpoint is not None:
                checkpoint()
            time.sleep(poll_s)
            if checkpoint is not None:
                checkpoint()
            after = self.capture_grid(region=region, hwnd=hwnd)
            diff = frame_diff(before_grid, after)
            if diff > best:
                best = diff
            if diff >= threshold:
                return True, diff
        return False, best

    def fresh_jpeg_b64(self, hwnd=None, max_width: int = 1280, max_age: float = 0.45, *,
                       mask_passwords: bool = True) -> tuple[str, dict] | None:
        """Encodes the live RAM frame as base64 JPEG when fresh (0 ms screen capture overhead)."""
        with self._lock:
            snap = self._frame
            cached_elems = list(self._elements) if (self._elements_hwnd == (snap.hwnd if snap else 0)) else []
        if snap is None or snap.image is None:
            return None
        if time.monotonic() - snap.timestamp > max_age:
            return None
        if hwnd is not None and snap.hwnd != hwnd:
            return None
        try:
            img = fit_image_long_edge(snap.image, max_width)
            if mask_passwords and cached_elems:
                img = blackout_password_fields(img, cached_elems, snap.region)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85)
            return base64.b64encode(buf.getvalue()).decode("ascii"), dict(snap.region)
        except Exception:
            return None

    def _tick(self):
        from . import desktop
        import win32gui

        hwnd = desktop._get_target_app_window()
        if not hwnd:
            return
        try:
            title = win32gui.GetWindowText(hwnd)[:200]
        except Exception:
            title = ""

        # 1. Grab monitor frame into RAM + compute tiny diff grid (~12 ms CPU)
        try:
            img, region = _grab_monitor_image(hwnd)
            grid = compute_grid(img)
        except Exception:
            return
        now = time.monotonic()
        keep, changed, _ = self._gate.check(img, now)
        with self._lock:
            self._frame_seq += 1
            seq = self._frame_seq
            snap = FrameSnapshot(timestamp=now, hwnd=hwnd, title=title, region=region, grid=grid, image=img, seq=seq)
            self._frame = snap
            if keep or not self._ring:
                self._ring.append(snap)
            if changed:
                self._frame_event.set()
            need_uia = False
            if self._elements_hwnd != hwnd:
                need_uia = True
            elif now - self._elements_at >= 2.5:
                need_uia = True
            elif (changed or frame_diff(self._last_uia_grid, grid) >= 0.018) and now - self._elements_at >= 0.45:
                need_uia = True

        # 2. Only walk UIA tree when window changed or screen pixels actually changed!
        if need_uia:
            try:
                elements = _walk_window_elements(hwnd, max_elements=220, budget_s=0.80)
                with self._lock:
                    self._elements = elements
                    self._elements_hwnd = hwnd
                    self._elements_at = time.monotonic()
                    self._last_uia_grid = grid
            except Exception as exc:
                log.debug("ScreenObserver UIA walk skipped: %s", exc)

    def _loop(self):
        com_ctx = None
        try:
            import uiautomation as auto
            com_ctx = auto.UIAutomationInitializerInThread()
            com_ctx.__enter__()
        except Exception:
            com_ctx = None
        interval = 1.0 / self.hz
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                if not self._paused.is_set():
                    suppressed = False
                    if self._suppress_check is not None:
                        try:
                            suppressed = bool(self._suppress_check())
                        except Exception:
                            suppressed = False
                    if not suppressed:
                        try:
                            self._tick()
                        except Exception:
                            log.debug("ScreenObserver tick error", exc_info=True)
                elapsed = time.monotonic() - started
                wait_s = max(0.05, interval - elapsed)
                self._stop.wait(wait_s)
        finally:
            if com_ctx is not None:
                try:
                    com_ctx.__exit__(None, None, None)
                except Exception:
                    pass
