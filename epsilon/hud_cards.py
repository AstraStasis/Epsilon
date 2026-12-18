"""Phase 14: Jarvis floating HUD info cards, drawn apart from epsilon/ui.py (whose AST must not change).

Every card is its own borderless per-pixel-alpha Win32 layered window, sized to its content:
- `CardRenderer` (Pillow) measures the real text layout and picks the card width with balanced line
  wrapping, then draws anti-aliased chamfered glass, an accent glow, Segoe Fluent icons, Bahnschrift numerals,
  and a per-kind layout (timer ring, weather hero, resource bars, code block, live captions).
- `HudCardManager` is the headless state/animation engine (fully testable without a display): a
  "projector beam" unfold in, collapse out, spring-physics stack reflow, spring size morphing when content
  changes, and long-lived cards (timers, recordings, sentry) that shrink to compact pills and expand on hover.
- `HudOverlay` runs one supervisor thread: a Win32 message pump plus a 60 FPS render loop that only pushes
  frames that changed. Windows are WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST, so they never take
  focus, and non-forced cards are dropped while a fullscreen game or presentation has the screen.

Pillow and ctypes are imported only inside the HUD thread; importing this module stays light.
"""
from dataclasses import dataclass, field
import logging
import math
import itertools
import queue
import re
import threading
import time
from urllib.parse import urlparse

log = logging.getLogger("epsilon")

# ----------------------------------------------------------------------------------- palette
BG_TOP = (14, 21, 34)
BG_BOTTOM = (6, 10, 18)
BG_ALPHA = 0.95
EDGE = (48, 70, 98)
TEXT = (230, 236, 244)
SOFT = (156, 170, 190)
MUTED = (104, 120, 142)
TRACK = (30, 44, 64)
ACCENTS = {
    "info": "#38bdf8",
    "weather": "#38bdf8",
    "timer": "#fbbf24",
    "source": "#38bdf8",
    "code": "#a78bfa",
    "system": "#34d399",
    "caption": "#cbd5e1",
    "drop": "#34d399",
    "vision": "#2dd4bf",
    "diagram": "#a78bfa",
    "alert": "#fb7185",
    "record": "#f43f5e",
    "focus": "#f59e0b",
    "money": "#4ade80",
}
# Segoe Fluent Icons / Segoe MDL2 Assets code points (same points in both fonts).
ICONS = {
    "info": 0xE946, "clock": 0xE121, "timer": 0xE916, "sun": 0xE706, "cloud": 0xE753, "link": 0xE71B,
    "code": 0xE943, "alert": 0xE7BA, "eye": 0xE890, "camera": 0xE722, "caption": 0xE7F0, "mic": 0xE720,
    "record": 0xE7C8, "shield": 0xEA18, "money": 0xE8C7, "download": 0xE896, "globe": 0xE774,
    "copy": 0xE8C8, "chart": 0xE9D9, "chip": 0xE950, "note": 0xE70B, "heart": 0xEB51, "phone": 0xE8EA,
    "calendar": 0xE787, "gauge": 0xEC4A, "thermo": 0xE9CA, "layers": 0xE81E, "target": 0xF272,
}
KIND_ICON = {
    "info": "info", "weather": "sun", "timer": "timer", "source": "link", "code": "code", "system": "chip",
    "caption": "caption", "drop": "phone", "vision": "eye", "diagram": "layers", "alert": "alert",
    "record": "record", "focus": "target", "money": "money",
}
POSITIONS = ("top_right", "bottom_right", "top_left", "bottom_left")

# ----------------------------------------------------------------------------------- geometry (logical px)
MAX_VISIBLE_CARDS = 4
MIN_W, MAX_W = 232, 420
CAPTION_MIN_W, CAPTION_W = 360, 640
COMPACT_H = 38
PAD = 16
CARD_GAP = 10
SCREEN_MARGIN = 20
CAPTION_MARGIN = 84
GLOW = 18
SLIDE_PX = 22.0
MAX_BODY = 600
MAX_LINES = 7

# ----------------------------------------------------------------------------------- motion
ENTER_SEC = 0.48
EXIT_SEC = 0.34
TARGET_ALPHA = 1.0
STACK_SPRING = (260.0, 28.0)   # stiffness, damping (zeta ~0.87: settles with a hint of overshoot)
SIZE_SPRING = (300.0, 33.0)    # zeta ~0.95: content morphs without wobble
COMPACT_AFTER = 6.0
DEDUPE_SEC = 2.5


def ease_out_cubic(t):
    t = max(0.0, min(1.0, float(t)))
    return 1.0 - (1.0 - t) ** 3


def ease_in_cubic(t):
    t = max(0.0, min(1.0, float(t)))
    return t ** 3


def ease_out_quint(t):
    t = max(0.0, min(1.0, float(t)))
    return 1.0 - (1.0 - t) ** 5


def _seg(t, start, end):
    """Maps t in [start, end] to 0..1 (clamped), for staggered animation tracks."""
    return max(0.0, min(1.0, (t - start) / max(1e-6, end - start)))


def spring_step(pos, vel, target, dt, stiffness=260.0, damping=28.0):
    """Semi-implicit Euler spring with fixed substeps (stable at any frame rate). Returns (pos, vel)."""
    steps = max(1, int(math.ceil(dt / (1.0 / 240.0))))
    h = dt / steps
    for _ in range(steps):
        vel += (stiffness * (target - pos) - damping * vel) * h
        pos += vel * h
    if abs(target - pos) < 0.05 and abs(vel) < 0.5:
        return float(target), 0.0
    return pos, vel


def format_clock(seconds):
    total = max(0, int(math.ceil(float(seconds) - 1e-6)))
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"


def reading_seconds(text):
    """Time to read a card at a relaxed pace, so long cards don't vanish mid-sentence."""
    return min(24.0, 2.0 + len(str(text or "").split()) * 0.3)


_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")
_SERIAL = itertools.count(1)
# Bahnschrift (titles, meta, footers) lacks arrows; these stand-ins exist in it.
_DISPLAY_GLYPHS = str.maketrans({"→": "›", "←": "‹", "⇄": "‹›", "↔": "‹›", "↗": "›", "•": "·"})


def _clean(text, limit, newlines=False, code=False):
    if code:  # keep indentation and spacing; only tabs and control characters change
        value = _CONTROL.sub(" ", str(text or "").replace("\t", "    ").replace("\r", ""))
        return value.strip("\n")[:limit]
    value = _CONTROL.sub(" ", str(text or ""))
    if not newlines:
        value = value.replace("\n", " ")
    value = re.sub(r"[ \t]+", " ", value).strip()
    return value[:limit]


def _safe_url(url):
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    return text if parsed.scheme in ("http", "https") and parsed.netloc else ""


def _metrics(rows):
    """[(label, fraction 0..1, value text)], at most 5; anything malformed is dropped."""
    out = []
    for row in list(rows or [])[:5]:
        try:
            if isinstance(row, dict):
                label, frac, value = row.get("label"), row.get("fraction"), row.get("value", "")
            else:
                label, frac, value = (list(row) + ["", 0.0, ""])[:3]
            out.append((_clean(label, 28), max(0.0, min(1.0, float(frac or 0.0))), _clean(value, 16)))
        except (TypeError, ValueError):
            continue
    return out


def _hex(color):
    color = str(color).lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


CARD_FIELDS = ("kind", "title", "body", "ttl", "url", "copy_text", "countdown_s", "card_id", "hero", "subtitle",
               "metrics", "footer", "icon", "persistent", "count_up", "compact_after")


def card_payload(payload, default_ttl=8.0):
    """Normalizes a worker/supervisor payload ({category, duration_s, ...}) to HudCardManager.push kwargs."""
    payload = payload if isinstance(payload, dict) else {}
    out = {key: payload[key] for key in CARD_FIELDS if payload.get(key) not in (None, "")}
    out["kind"] = str(payload.get("kind") or payload.get("category") or "info").lower()
    out["title"] = str(payload.get("title") or "Epsilon")
    out["body"] = str(payload.get("body") or "")
    ttl = payload.get("ttl") or payload.get("duration_s") or default_ttl
    try:
        out["ttl"] = float(ttl)
    except (TypeError, ValueError):
        out["ttl"] = float(default_ttl)
    try:
        out["countdown_s"] = max(0.0, float(payload.get("countdown_s") or 0.0))
    except (TypeError, ValueError):
        out["countdown_s"] = 0.0
    return out


# ----------------------------------------------------------------------------------- state
@dataclass
class HudCard:
    card_id: str
    kind: str
    title: str
    body: str
    ttl: float = 8.0
    url: str = ""
    copy_text: str = ""
    countdown_s: float = 0.0
    created_at: float = field(default_factory=time.monotonic)
    hero: str = ""
    subtitle: str = ""
    metrics: list = field(default_factory=list)
    footer: str = ""
    icon: str = ""
    persistent: bool = False
    count_up: bool = False
    compact_after: float = None
    # Live animation state
    phase: str = "entering"  # entering | visible | exiting | done
    phase_at: float = 0.0
    alpha: float = 0.0
    offset_x: float = SLIDE_PX
    reveal_x: float = 0.0     # horizontal beam width (0..1)
    reveal_y: float = 0.0     # vertical unfold (0..1)
    content_alpha: float = 0.0
    scan: float = 0.0         # post-unfold scan sweep position (0 = none)
    y_pos: float = 0.0
    y_vel: float = 0.0
    target_y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    w_vel: float = 0.0
    h_vel: float = 0.0
    target_w: int = 0
    target_h: int = 0
    hovered: bool = False
    glow: float = 0.0         # hover glow (0..1)
    flash: float = 0.0        # update/attention pulse (decays)
    remaining: float = 0.0
    total: float = 0.0
    progress: float = 1.0
    elapsed: float = 0.0
    visible_for: float = 0.0
    compact: bool = False
    finished: bool = False
    finished_at: float = 0.0
    copied_at: float = -10.0
    version: int = 0
    accent: str = "#38bdf8"
    lane: str = "main"
    stamp: str = ""
    uid: int = 0              # unique per card object: render caches never confuse a reused card_id

    def __post_init__(self):
        self.uid = next(_SERIAL)
        self.kind = str(self.kind or "info").lower()
        self.title = _clean(self.title or self.kind, 40).replace("->", "→").translate(_DISPLAY_GLYPHS).upper()
        self.body = _clean(self.body, MAX_BODY, newlines=True, code=self.kind == "code")
        self.hero = _clean(self.hero, 18)
        self.subtitle = _clean(self.subtitle, 64)
        self.footer = _clean(self.footer, 64).translate(_DISPLAY_GLYPHS).upper()
        self.url = _safe_url(self.url)
        self.copy_text = str(self.copy_text or "")[:4000]
        self.metrics = _metrics(self.metrics)
        self.icon = self.icon if self.icon in ICONS else KIND_ICON.get(self.kind, "info")
        self.accent = ACCENTS.get(self.kind, ACCENTS["info"])
        self.lane = "caption" if self.kind == "caption" else "main"
        self.phase_at = self.created_at
        self.count_up = bool(self.count_up)
        self.persistent = bool(self.persistent) or self.count_up
        self.countdown_s = max(0.0, float(self.countdown_s or 0.0))
        self.ttl = max(1.0, float(self.ttl or 8.0), reading_seconds(" ".join((self.title, self.subtitle, self.body))))
        self.total = self.countdown_s if self.countdown_s > 0 else self.ttl
        self.remaining = self.total
        if self.compact_after is None:
            self.compact_after = min(self.ttl, COMPACT_AFTER)
        self.compact_after = max(1.0, float(self.compact_after))
        self.stamp = time.strftime("%H:%M")

    @property
    def pinned(self):
        """Long-lived cards (timers, recordings, sentry) hold the top of the stack and can go compact."""
        return self.countdown_s > 0 or self.persistent

    @property
    def clock_text(self):
        if self.countdown_s > 0:
            return format_clock(0 if self.finished else self.remaining)
        if self.count_up:
            return format_clock(self.elapsed)
        return ""

    @property
    def height(self):  # pre-overhaul name, kept for callers
        return int(round(self.h or self.target_h))


def estimate_size(card, compact):
    """Display-free size estimate (tests, and before the renderer is ready). Logical px."""
    if compact:
        main = card.clock_text or card.hero or card.title
        return int(96 + 8 * len(main) + 6 * len(card.title[:16])), COMPACT_H
    caption = card.lane == "caption"
    lo, hi = (CAPTION_MIN_W, CAPTION_W) if caption else (MIN_W, MAX_W)
    paras = card.body.split("\n") if card.body else []
    longest = max([len(p) for p in paras] + [len(card.title) + 10, len(card.subtitle) + 8])
    w = max(lo, min(hi, 2 * PAD + 7 * longest))
    per_line = max(10, (w - 2 * PAD) // 7)
    lines = min(MAX_LINES, sum(max(1, math.ceil(len(p) / per_line)) for p in paras))
    h = 46 + lines * 19 + 28 * len(card.metrics) + 14
    if card.hero or card.clock_text:
        h += 44
    if card.footer or card.url or card.copy_text:
        h += 20
    return int(w), int(h)


class HudCardManager:
    """Headless state & 60 FPS animation engine for the floating HUD cards (sizes in physical px)."""

    def __init__(self, position="top_right", default_ttl=8.0, max_cards=MAX_VISIBLE_CARDS, clock=time.monotonic,
                 measure=None, scale=1.0, top_margin=None):
        self.position = position if position in POSITIONS else "top_right"
        self.default_ttl = max(2.0, float(default_ttl))
        self.max_cards = max(1, int(max_cards))
        self.clock = clock
        self.scale = max(0.5, float(scale))
        self.top_margin = float(SCREEN_MARGIN if top_margin is None else top_margin)
        self.measure = measure or (lambda card, compact: tuple(int(v * self.scale) for v in estimate_size(card, compact)))
        self.cards = []
        self._seq = 0
        self._lock = threading.RLock()

    # ----------------------------------------------------------------- commands
    def push(self, kind="info", title="", body="", ttl=None, url="", copy_text="", countdown_s=0.0, card_id=None,
             **extra):
        """Adds a card, or updates the live card with the same card_id in place (it re-measures and morphs to
        its new size). Returns the card_id."""
        now = self.clock()
        extra = {key: value for key, value in extra.items() if key in CARD_FIELDS}
        with self._lock:
            existing = next((c for c in self.cards if card_id and c.card_id == card_id and c.phase != "done"), None)
            if existing is not None:
                self._update(existing, now, kind, title, body, ttl, url, copy_text, countdown_s, extra)
                return existing.card_id
            fresh = HudCard(card_id=card_id or "", kind=kind, title=title or kind, body=body,
                            ttl=ttl if ttl is not None else self.default_ttl, url=url, copy_text=copy_text,
                            countdown_s=countdown_s, created_at=now, **extra)
            if not card_id:  # the same transient card twice in a row: refresh it instead of stacking a copy
                twin = next((c for c in self.cards if c.phase in ("entering", "visible") and not c.pinned
                             and (c.kind, c.title, c.body) == (fresh.kind, fresh.title, fresh.body)
                             and now - c.created_at < DEDUPE_SEC + c.ttl), None)
                if twin is not None:
                    twin.remaining, twin.flash = twin.total, 1.0
                    return twin.card_id
            self._seq += 1
            fresh.card_id = card_id or f"hud-{self._seq}"
            fresh.offset_x = self._slide_sign() * SLIDE_PX * self.scale
            self._evict(fresh.lane, now)
            self.cards.append(fresh)
            self._retarget(fresh, snap=True)
            self._layout(snap_id=fresh.card_id)
            return fresh.card_id

    def _update(self, card, now, kind, title, body, ttl, url, copy_text, countdown_s, extra):
        merged = {
            "kind": kind or card.kind, "title": title or card.title, "body": body or card.body,
            "ttl": ttl if ttl is not None else self.default_ttl, "url": url or card.url,
            "copy_text": copy_text or card.copy_text, "countdown_s": countdown_s,
            "hero": extra.get("hero", card.hero), "subtitle": extra.get("subtitle", card.subtitle),
            "metrics": extra.get("metrics", card.metrics), "footer": extra.get("footer", card.footer),
            "icon": extra.get("icon", card.icon), "persistent": extra.get("persistent", card.persistent),
            "count_up": extra.get("count_up", card.count_up),
            "compact_after": extra.get("compact_after", card.compact_after),
        }
        fresh = HudCard(card_id=card.card_id, created_at=now, **merged)
        for name in ("kind", "title", "body", "hero", "subtitle", "metrics", "footer", "icon", "url", "copy_text",
                     "accent", "lane", "persistent", "count_up", "compact_after", "ttl"):
            setattr(card, name, getattr(fresh, name))
        if fresh.countdown_s > 0:
            card.countdown_s, card.total, card.remaining = fresh.countdown_s, fresh.countdown_s, fresh.countdown_s
            card.finished, card.visible_for = False, 0.0
        elif card.countdown_s <= 0 or card.finished:
            card.total = card.remaining = fresh.ttl
        card.version += 1
        card.flash = 1.0
        if card.phase == "exiting":  # resurrect from wherever the collapse got to
            card.phase, card.phase_at = "entering", now - ENTER_SEC * 0.5 * card.reveal_y
        self._retarget(card)

    def dismiss(self, card_id=None):
        """Animates a card out. card_id=None dismisses all; a trailing '*' matches a prefix ('timer:*')."""
        now = self.clock()
        with self._lock:
            for card in self.cards:
                if self._matches(card.card_id, card_id) and card.phase in ("entering", "visible"):
                    card.phase, card.phase_at = "exiting", now

    @staticmethod
    def _matches(cid, pattern):
        if pattern is None:
            return True
        pattern = str(pattern)
        return cid.startswith(pattern[:-1]) if pattern.endswith("*") else cid == pattern

    def set_hovered(self, card_id, hovered):
        with self._lock:
            for card in self.cards:
                if card.card_id == card_id:
                    card.hovered = bool(hovered)

    def click(self, card_id):
        """Left click: open a safe link, copy the card's text, or dismiss. Returns the action for the host."""
        now = self.clock()
        with self._lock:
            card = next((c for c in self.cards if c.card_id == card_id and c.phase != "done"), None)
            if card is None:
                return {}
            if card.url:
                card.phase, card.phase_at = "exiting", now
                return {"open": card.url}
            if card.copy_text:
                card.copied_at, card.flash = now, 1.0
                card.remaining = min(card.remaining, 2.5) if not card.pinned else card.remaining
                return {"copy": card.copy_text}
            if card.phase in ("entering", "visible"):
                card.phase, card.phase_at = "exiting", now
            return {"dismiss": card_id}

    def find(self, card_id):
        with self._lock:
            return next((c for c in self.cards if c.card_id == card_id), None)

    # ----------------------------------------------------------------- layout
    def _slide_sign(self):
        return 1.0 if self.position.endswith("right") else -1.0

    def _evict(self, lane, now):
        active = [c for c in self.cards if c.lane == lane and c.phase in ("entering", "visible")]
        while len(active) >= self.max_cards:
            victim = next((c for c in active if not c.pinned), active[0])
            active.remove(victim)
            victim.phase, victim.phase_at = "exiting", now

    def _retarget(self, card, snap=False):
        tw, th = self.measure(card, card.compact and not card.hovered)
        card.target_w, card.target_h = int(tw), int(th)
        if snap or card.w <= 0:
            card.w, card.h, card.w_vel, card.h_vel = float(tw), float(th), 0.0, 0.0

    def _ordered(self, lane):
        cards = [c for c in self.cards if c.lane == lane and c.phase != "done"]
        pinned = [c for c in cards if c.pinned]
        rest = [c for c in cards if not c.pinned]
        return pinned + rest[::-1]  # pins first, then the newest transient card nearest the corner

    def _layout(self, snap_id=None):
        gap = CARD_GAP * self.scale
        for lane in ("main", "caption"):
            cursor = float(self.top_margin if lane == "main" else CAPTION_MARGIN) * self.scale
            for card in self._ordered(lane):
                if card.phase == "entering":
                    slot = card.target_h * max(0.04, card.reveal_y)
                elif card.phase == "exiting":
                    slot = card.target_h * card.reveal_y
                else:
                    slot = float(card.target_h)
                # Unfolding/collapsing cards are centred in their growing/shrinking slot; settled cards spring.
                card.target_y = cursor + (slot - card.target_h) / 2.0
                if card.phase != "visible" or card.card_id == snap_id:
                    card.y_pos, card.y_vel = card.target_y, 0.0
                cursor += slot + gap * min(1.0, slot / max(1.0, card.target_h))

    # ----------------------------------------------------------------- frame step
    def tick(self, dt=1 / 60, now=None):
        """Advances all animations by dt seconds. Returns a snapshot list of live cards."""
        now = self.clock() if now is None else now
        dt = max(0.0, min(0.25, float(dt)))
        sign = self._slide_sign()
        slide = SLIDE_PX * self.scale
        with self._lock:
            for card in self.cards:
                elapsed = max(0.0, now - card.phase_at)
                if card.phase == "entering":
                    t = elapsed / ENTER_SEC
                    card.reveal_x = ease_out_cubic(_seg(t, 0.0, 0.38))
                    card.reveal_y = ease_out_quint(_seg(t, 0.22, 0.82))
                    card.content_alpha = ease_out_cubic(_seg(t, 0.42, 0.96))
                    card.alpha = TARGET_ALPHA * ease_out_cubic(_seg(t, 0.0, 0.32))
                    card.offset_x = sign * slide * (1.0 - ease_out_cubic(_seg(t, 0.0, 0.8)))
                    card.scan = _seg(t, 0.55, 1.0) if t < 1.0 else 0.0
                    if t >= 1.0:
                        card.phase, card.phase_at = "visible", now
                        card.reveal_x = card.reveal_y = card.content_alpha = 1.0
                        card.alpha, card.offset_x, card.scan = TARGET_ALPHA, 0.0, 0.0
                elif card.phase == "visible":
                    card.reveal_x = card.reveal_y = card.content_alpha = 1.0
                    card.alpha, card.offset_x, card.scan = TARGET_ALPHA, 0.0, 0.0
                    self._advance_clock(card, dt, now)
                elif card.phase == "exiting":
                    t = elapsed / EXIT_SEC
                    card.content_alpha = min(card.content_alpha, 1.0 - ease_in_cubic(_seg(t, 0.0, 0.35)))
                    card.reveal_y = min(card.reveal_y, 1.0 - ease_in_cubic(_seg(t, 0.2, 0.72)))
                    card.reveal_x = min(card.reveal_x, 1.0 - ease_in_cubic(_seg(t, 0.62, 1.0)))
                    card.alpha = min(card.alpha, TARGET_ALPHA * (1.0 - _seg(t, 0.75, 1.0)))
                    card.offset_x = sign * slide * 0.4 * ease_in_cubic(min(1.0, t))
                    card.scan = 0.0
                    if t >= 1.0:
                        card.phase = "done"
                card.glow += ((1.0 if card.hovered else 0.0) - card.glow) * min(1.0, dt * 12.0)
                card.flash = max(0.0, card.flash - dt * 1.4)
                if card.finished:
                    card.flash = max(card.flash, 0.5 - 0.5 * math.cos(2 * math.pi * 1.1 * (now - card.finished_at)))
                if card.phase != "done":
                    self._retarget(card)
                    card.w, card.w_vel = spring_step(card.w, card.w_vel, card.target_w, dt, *SIZE_SPRING)
                    card.h, card.h_vel = spring_step(card.h, card.h_vel, card.target_h, dt, *SIZE_SPRING)
            self.cards = [c for c in self.cards if c.phase != "done"]
            self._layout()
            for card in self.cards:
                if card.phase == "visible":
                    card.y_pos, card.y_vel = spring_step(card.y_pos, card.y_vel, card.target_y, dt, *STACK_SPRING)
            return list(self.cards)

    def _advance_clock(self, card, dt, now):
        card.visible_for += dt
        if card.count_up:
            before, card.elapsed = card.elapsed, now - card.created_at
            if before < 3600 <= card.elapsed:
                card.version += 1  # the clock grows an hours field: re-measure
        if card.countdown_s > 0 and not card.finished:
            card.remaining = max(0.0, card.remaining - dt)  # a timer keeps counting while hovered
            if card.remaining <= 0.0:
                card.finished, card.finished_at = True, now
                card.compact, card.flash = False, 1.0
                card.total = card.remaining = card.ttl
                card.version += 1
        elif not card.persistent or card.finished:
            if not card.hovered:
                card.remaining = max(0.0, card.remaining - dt)
            if card.remaining <= 0.0:
                card.phase, card.phase_at = "exiting", now
        card.progress = 1.0 if card.persistent else max(0.0, min(1.0, card.remaining / max(0.1, card.total)))
        compact = card.pinned and not card.finished and card.visible_for >= card.compact_after
        if compact != card.compact:
            card.compact = compact
            card.version += 1


# ----------------------------------------------------------------------------------- rendering (Pillow)
FONT_FILES = {
    "display": ("bahnschrift.ttf", "segoeui.ttf"),
    "ui": ("segoeui.ttf",),
    "ui_semibold": ("seguisb.ttf", "segoeuib.ttf", "segoeui.ttf"),
    "mono": ("CascadiaMono.ttf", "consola.ttf"),
    "icons": ("SegoeIcons.ttf", "segmdl2.ttf"),
}
FONT_ROLES = {
    "title": ("display", 11.5, "SemiBold"),
    "meta": ("display", 10, "Regular"),
    "hero": ("display", 34, "SemiLight"),
    "pill": ("display", 15, "SemiBold"),
    "pill_label": ("display", 10, "SemiBold"),
    "body": ("ui", 13, None),
    "caption": ("ui_semibold", 17, None),
    "subtitle": ("ui_semibold", 13.5, None),
    "mono": ("mono", 12, None),
    "metric": ("ui", 11.5, None),
    "metric_value": ("display", 11.5, "SemiBold"),
    "icon": ("icons", 14, None),
    "icon_pill": ("icons", 14, None),
    "icon_small": ("icons", 10, None),
}
SUPERSAMPLE = 3


class CardRenderer:
    """Measures and draws cards as RGBA images (card plus a GLOW margin on every side)."""

    def __init__(self, scale=1.0):
        from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
        self.Image, self.ImageChops, self.ImageDraw, self.ImageFilter, self.ImageFont = (
            Image, ImageChops, ImageDraw, ImageFilter, ImageFont)
        self.s = max(0.5, float(scale))
        self.g = self.px(GLOW)
        self._fonts = {}
        self._layouts = {}
        self._chrome = {}
        self._content = {}
        self._glow_scaled = {}
        self._sprites = {}

    def px(self, value):
        return int(round(value * self.s))

    # ----------------------------------------------------------------- fonts & text
    def font(self, role):
        cached = self._fonts.get(role)
        if cached is not None:
            return cached
        family, size, variation = FONT_ROLES[role]
        size_px = max(6, int(round(size * self.s)))
        font = None
        for name in FONT_FILES[family]:
            try:
                font = self.ImageFont.truetype(name, size_px)
                if variation:
                    try:
                        font.set_variation_by_name(variation)
                    except Exception:
                        pass
                break
            except OSError:
                continue
        if font is None:
            font = self.ImageFont.load_default(size_px)
        self._fonts[role] = font
        return font

    def line_h(self, role, spacing=1.18):
        ascent, descent = self.font(role).getmetrics()
        return int(round((ascent + descent) * spacing))

    def text_w(self, text, role, tracking=0.0):
        font = self.font(role)
        if not tracking:
            return font.getlength(text)
        return sum(font.getlength(ch) for ch in text) + tracking * self.s * max(0, len(text) - 1)

    def wrap(self, text, role, width, max_lines=MAX_LINES):
        font = self.font(role)
        if role == "mono":
            return self._wrap_code(text, font, width, max_lines)
        lines = []
        for para in str(text or "").split("\n"):
            words = para.split()
            if not words:
                lines.append("")
                continue
            cur = ""
            for word in words:
                while font.getlength(word) > width and len(word) > 1:
                    cut = max(1, int(len(word) * width / max(1.0, font.getlength(word))))
                    while cut > 1 and font.getlength(word[:cut]) > width:
                        cut -= 1
                    if cur:
                        lines.append(cur)
                        cur = ""
                    lines.append(word[:cut])
                    word = word[cut:]
                trial = f"{cur} {word}" if cur else word
                if font.getlength(trial) <= width:
                    cur = trial
                else:
                    lines.append(cur)
                    cur = word
            lines.append(cur)
        while lines and not lines[-1]:
            lines.pop()
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            last = lines[-1]
            while last and font.getlength(last + "…") > width:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
        return lines

    @staticmethod
    def _wrap_code(text, font, width, max_lines):
        """Code keeps its indentation; overlong lines break at a character and continue indented."""
        lines = []
        for raw in str(text or "").split("\n"):
            line = raw.rstrip()
            indent = line[:len(line) - len(line.lstrip(" "))]
            if font.getlength(indent + "  ") > width / 2:
                indent = ""
            for _ in range(60):
                if font.getlength(line) <= width or len(line) <= 1:
                    break
                cut = len(line) - 1
                while cut > 1 and font.getlength(line[:cut]) > width:
                    cut -= 1
                lines.append(line[:cut])
                line = indent + "  " + line[cut:].lstrip(" ")
                if len(indent) + 2 >= len(line):
                    break
            lines.append(line)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = lines[-1][:-1].rstrip() + "…"
        return lines

    def balanced_width(self, text, role, lo, hi):
        """Narrowest width in [lo, hi] that keeps the line count of a wrap at hi (no ragged last line)."""
        target = len(self.wrap(text, role, hi))
        if target <= 1:
            return min(hi, max(lo, int(math.ceil(max([self.font(role).getlength(p) for p in text.split("\n")] or [0])))))
        a, b = lo, hi
        while b - a > 4:
            mid = (a + b) // 2
            if len(self.wrap(text, role, mid)) <= target:
                b = mid
            else:
                a = mid
        return b

    def fit(self, text, role, width, tracking=0.0):
        if self.text_w(text, role, tracking) <= width:
            return text
        while text and self.text_w(text + "…", role, tracking) > width:
            text = text[:-1]
        return text.rstrip() + "…"

    # ----------------------------------------------------------------- layout
    def measure(self, card, compact):
        layout = self.layout(card, compact)
        return layout["w"], layout["h"]

    def layout(self, card, compact):
        key = (card.uid, card.version, bool(compact))
        cached = self._layouts.get(key)
        if cached is not None:
            return cached
        if len(self._layouts) > 64:
            self._layouts.clear()
        layout = self._layout_compact(card) if compact else self._layout_full(card)
        layout["compact"] = bool(compact)
        self._layouts[key] = layout
        return layout

    def _clock_template(self, card):
        if card.countdown_s > 0:
            return "0:00:00" if card.countdown_s >= 3600 else "00:00"
        if card.count_up:
            return "0:00:00" if card.elapsed >= 3600 else "00:00"
        return ""

    def _layout_compact(self, card):
        px = self.px
        pad = px(PAD * 0.8)
        main = self._clock_template(card) or card.hero or card.title
        label = card.title if (card.countdown_s > 0 or card.count_up or card.hero) else card.subtitle.upper()
        label = self.fit(label, "pill_label", px(110), tracking=1.2)
        x = pad
        icon_x = x
        x += px(16) + px(9)
        main_x = x
        main_w = self.text_w(main.replace("0", "8"), "pill") if card.clock_text else self.text_w(main, "pill")
        x += main_w + px(10)
        label_x = x
        if label:
            x += self.text_w(label, "pill_label", 1.2) + px(10)
        badge = None
        if card.countdown_s > 0 or card.count_up:
            badge = (x, px(10), px(18))
            x += px(18) + px(2)
        w = int(math.ceil(x + pad - px(4)))
        h = px(COMPACT_H)
        return {"w": max(w, px(120)), "h": h, "pad": pad, "icon_xy": (icon_x, h // 2), "main": main,
                "main_xy": (main_x, h // 2), "label": label, "label_xy": (label_x, h // 2), "badge": badge}

    def _layout_full(self, card):
        px = self.px
        caption = card.lane == "caption"
        pad = px(PAD)
        lo, hi = (px(CAPTION_MIN_W), px(CAPTION_W)) if caption else (px(MIN_W), px(MAX_W))
        body_role = "caption" if caption else ("mono" if card.kind == "code" else "body")
        inset = px(10) if card.kind == "code" else 0
        clock = self._clock_template(card)
        hero = card.hero or clock
        hero_w = self.text_w(hero.replace("0", "8") if clock and not card.hero else hero, "hero") if hero else 0
        ring = px(46) if card.countdown_s > 0 else 0
        sub_role = "subtitle"
        footer = card.footer or (urlparse(card.url).netloc.upper().removeprefix("WWW.") if card.url else "")
        if not footer and card.copy_text:
            footer = "CLICK TO COPY"

        needs = [pad + px(24) + self.text_w(card.title, "title", 1.6) + px(18) + self.text_w("00:00", "meta") + pad]
        if hero:
            side = max(self.text_w(card.subtitle, sub_role), self.text_w(card.body, "body") if not card.body.count("\n")
                       and len(card.body) < 34 and card.kind == "timer" else 0)
            needs.append(pad + hero_w + px(16) + min(side, px(200)) + (ring + px(14) if ring else 0) + pad)
        elif card.subtitle:
            needs.append(2 * pad + min(self.text_w(card.subtitle, sub_role), hi - 2 * pad))
        if card.metrics:
            needs.append(px(268))
        if footer:
            needs.append(2 * pad + px(20) + self.text_w(footer, "meta", 1.2))
        body_text = card.body
        timer_label = card.kind == "timer" and hero and body_text and "\n" not in body_text and len(body_text) < 34
        if body_text and not timer_label:
            natural = self.balanced_width(body_text, body_role, max(px(120), lo - 2 * pad - 2 * inset),
                                          hi - 2 * pad - 2 * inset)
            needs.append(natural + 2 * pad + 2 * inset)
        w = int(max(lo, min(hi, math.ceil(max(needs)))))
        w += w % 2
        inner = w - 2 * pad

        y = px(13)
        layout = {"w": w, "pad": pad, "header_y": y + px(8), "icon_xy": (pad + px(7), y + px(8)),
                  "title": self.fit(card.title, "title", inner - px(64), 1.6), "title_xy": (pad + px(24), y + px(8)),
                  "meta_xy": (w - pad, y + px(8)), "body_role": body_role}
        y += px(16) + px(9)
        layout["divider_y"] = y
        y += px(12)
        if hero:
            hero_h = self.line_h("hero", 1.0)
            layout["hero"] = {"text": card.hero, "clock": bool(clock and not card.hero), "xy": (pad - px(1), y),
                              "h": hero_h}
            side_x = pad + hero_w + px(16)
            side_w = inner - hero_w - px(16) - (ring + px(14) if ring else 0)
            mid = y + hero_h // 2
            sub_lines = []
            if card.subtitle:
                sub_lines.append((self.fit(card.subtitle, sub_role, side_w), sub_role, TEXT))
            if timer_label:
                sub_lines.append((self.fit(body_text, "body", side_w), "body", SOFT))
            layout["side"] = {"x": side_x, "mid": mid, "lines": sub_lines}
            if ring:
                layout["ring"] = (w - pad - ring, mid - ring // 2, ring)
            y += hero_h + px(8)
        elif card.subtitle:
            layout["subtitle"] = (self.fit(card.subtitle, sub_role, inner), (pad, y))
            y += self.line_h(sub_role) + px(2)
        if body_text and not timer_label:
            lines = self.wrap(body_text, body_role, inner - 2 * inset)
            lh = self.line_h(body_role, 1.28 if caption else 1.22)
            top = y + (inset // 2 if inset else 0)
            layout["body"] = {"lines": lines, "xy": (pad + inset, top + inset // 2), "lh": lh}
            if inset:
                layout["inset_box"] = (pad, top - px(2), w - pad, top + inset + len(lines) * lh + px(2))
                y = layout["inset_box"][3] + px(6)
            else:
                y += len(lines) * lh + px(4)
        if card.metrics:
            rows = []
            y += px(4)
            for label, frac, value in card.metrics:
                rows.append({"label": self.fit(label, "metric", inner - px(70)), "value": value, "frac": frac,
                             "y": y})
                y += px(29)
            layout["metrics"] = rows
        if footer:
            y += px(4)
            layout["footer"] = {"text": self.fit(footer, "meta", inner - px(22), 1.2), "xy": (pad, y),
                                "icon": "link" if card.url else ("copy" if card.copy_text else "")}
            y += px(16)
        y += px(14)
        layout["h"] = int(y)
        layout["bar"] = card.countdown_s <= 0 and not card.persistent
        return layout

    # ----------------------------------------------------------------- chrome
    def _shape(self, w, h, scale=1.0):
        g = self.g
        c1 = min(self.px(14), h * 0.32)
        c2 = min(self.px(9), h * 0.22)
        pts = [(g, g), (g + w - c1, g), (g + w, g + c1), (g + w, g + h), (g + c2, g + h), (g, g + h - c2)]
        return [(x * scale, y * scale) for x, y in pts], c1

    def chrome(self, w, h, accent):
        """(glow layer, glass body layer, alpha mask) for a w x h card. Cached per size and accent."""
        key = (w, h, accent)
        cached = self._chrome.get(key)
        if cached is not None:
            return cached
        if len(self._chrome) > 24:
            self._chrome.clear()
            self._glow_scaled.clear()
        Image, ImageDraw = self.Image, self.ImageDraw
        ss, g = SUPERSAMPLE, self.g
        W, H = w + 2 * g, h + 2 * g
        acc = _hex(accent)
        pts, c1 = self._shape(w, h, ss)

        def downsample(img):
            return img.resize((W, H), Image.Resampling.BOX)

        big = Image.new("L", (W * ss, H * ss), 0)
        ImageDraw.Draw(big).polygon(pts, fill=255)
        mask = downsample(big)

        big = Image.new("L", (W * ss, H * ss), 0)
        ImageDraw.Draw(big).line(pts + [pts[0], pts[1]], fill=255, width=max(ss, int(ss * self.s)), joint="curve")
        edge = self.ImageChops.multiply(downsample(big), mask)

        L = self.px(18)
        lw = max(2, int(round(2 * self.s))) * ss
        big = Image.new("L", (W * ss, H * ss), 0)
        d = ImageDraw.Draw(big)
        x0, y0, x1, y1 = g * ss, g * ss, (g + w) * ss, (g + h) * ss
        d.line([(x0, y0 + L * ss), (x0, y0), (x0 + L * ss, y0)], fill=255, width=lw, joint="curve")
        d.line([(x1 - L * ss, y1), (x1, y1), (x1, y1 - L * ss)], fill=255, width=lw, joint="curve")
        d.line([(x1 - c1 * ss - self.px(6) * ss, y0), (x1 - c1 * ss, y0), (x1, y0 + c1 * ss),
                (x1, y0 + c1 * ss + self.px(6) * ss)], fill=200, width=max(ss, lw // 2), joint="curve")
        brackets = downsample(big)

        glow_src = self.ImageChops.lighter(brackets, edge.point(lambda v: v // 2))
        glow_a = glow_src.filter(self.ImageFilter.GaussianBlur(self.px(7))).point(lambda v: min(255, int(v * 2.6)))
        glow = Image.new("RGBA", (W, H), acc + (0,))
        glow.putalpha(glow_a)

        grad = Image.linear_gradient("L").resize((W, H))
        body = Image.composite(Image.new("RGB", (W, H), BG_BOTTOM), Image.new("RGB", (W, H), BG_TOP), grad).convert("RGBA")
        body.putalpha(mask.point(lambda v: int(v * BG_ALPHA)))
        # Faint accent wash from the left edge gives every kind its own hue without a coloured slab.
        wash = Image.linear_gradient("L").rotate(90, expand=True).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        wash = wash.resize((W, H)).point(lambda v: max(0, int((v - 140) * 0.24)))
        tint = Image.new("RGBA", (W, H), acc + (0,))
        tint.putalpha(self.ImageChops.multiply(wash, mask))
        body.alpha_composite(tint)
        # Holographic scanlines, barely there.
        step = max(2, self.px(3))
        lines = Image.new("L", (W, H), 0)
        dl = ImageDraw.Draw(lines)
        for yy in range(g, g + h, step):
            dl.line([(g, yy), (g + w, yy)], fill=7)
        sheen = Image.new("RGBA", (W, H), (255, 255, 255, 0))
        sheen.putalpha(self.ImageChops.multiply(lines, mask))
        body.alpha_composite(sheen)
        top = Image.new("L", (W, H), 0)
        ImageDraw.Draw(top).line([(g + self.px(4), g + 1), (g + w - c1 - self.px(2), g + 1)], fill=26)
        hi = Image.new("RGBA", (W, H), (255, 255, 255, 0))
        hi.putalpha(top)
        body.alpha_composite(hi)
        edge_layer = Image.new("RGBA", (W, H), EDGE + (0,))
        edge_layer.putalpha(edge.point(lambda v: int(v * 0.9)))
        body.alpha_composite(edge_layer)
        bracket_layer = Image.new("RGBA", (W, H), acc + (0,))
        bracket_layer.putalpha(brackets)
        body.alpha_composite(bracket_layer)
        result = (glow, body, mask)
        self._chrome[key] = result
        return result

    def scaled_glow(self, key, glow, k):
        kq = round(max(0.0, min(2.0, k)) * 20) / 20
        cache_key = key + (kq,)
        cached = self._glow_scaled.get(cache_key)
        if cached is None:
            cached = glow.copy()
            cached.putalpha(glow.getchannel("A").point(lambda v: min(255, int(v * kq))))
            self._glow_scaled[cache_key] = cached
        return cached

    # ----------------------------------------------------------------- sprites
    def ring(self, size, frac, accent, done=False):
        q = int(round(max(0.0, min(1.0, frac)) * 360))
        key = ("ring", size, q, accent, done)
        cached = self._sprites.get(key)
        if cached is not None:
            return cached
        if len(self._sprites) > 400:
            self._sprites.clear()
        ss = 4
        Image = self.Image
        big = Image.new("RGBA", (size * ss, size * ss), (0, 0, 0, 0))
        d = self.ImageDraw.Draw(big)
        width = max(2, int(round(size * 0.075))) * ss
        box = (width // 2, width // 2, size * ss - width // 2 - 1, size * ss - width // 2 - 1)
        d.ellipse(box, outline=TRACK + (255,), width=width)
        if done:
            d.ellipse(box, outline=_hex(accent) + (255,), width=width)
        elif q > 0:
            d.arc(box, start=-90, end=-90 + q, fill=_hex(accent) + (255,), width=width)
        sprite = big.resize((size, size), Image.Resampling.LANCZOS)
        self._sprites[key] = sprite
        return sprite

    def dot(self, radius, color):
        key = ("dot", radius, color)
        cached = self._sprites.get(key)
        if cached is not None:
            return cached
        size = radius * 6
        img = self.Image.new("RGBA", (size, size), color + (0,))
        a = self.Image.new("L", (size, size), 0)
        d = self.ImageDraw.Draw(a)
        c = size // 2
        d.ellipse((c - radius * 2, c - radius * 2, c + radius * 2, c + radius * 2), fill=110)
        a = a.filter(self.ImageFilter.GaussianBlur(radius))
        self.ImageDraw.Draw(a).ellipse((c - radius, c - radius, c + radius, c + radius), fill=255)
        img.putalpha(a)
        self._sprites[key] = img
        return img

    def band(self, w, accent):
        key = ("band", w, accent)
        cached = self._sprites.get(key)
        if cached is None:
            hgt = self.px(26)
            grad = self.Image.linear_gradient("L").resize((w, hgt))
            alpha = grad.point(lambda v: int(46 * math.sin(math.pi * v / 255.0) ** 2))
            cached = self.Image.new("RGBA", (w, hgt), _hex(accent) + (0,))
            cached.putalpha(alpha)
            self._sprites[key] = cached
        return cached

    # ----------------------------------------------------------------- content
    def _tracked(self, draw, xy, text, role, fill, tracking, anchor="lm"):
        font = self.font(role)
        x, y = xy
        if anchor.startswith("r"):
            x -= self.text_w(text, role, tracking)
        for ch in text:
            draw.text((x, y), ch, font=font, fill=fill, anchor="l" + anchor[1])
            x += font.getlength(ch) + tracking * self.s

    def content(self, card, layout):
        """Static text/icons for a layout (dynamic clock, ring, bar and meta are drawn per frame)."""
        key = (card.uid, card.version, layout["compact"], layout["w"], layout["h"])
        cached = self._content.get(key)
        if cached is not None:
            return cached
        if len(self._content) > 24:
            self._content.clear()
        g = self.g
        W, H = layout["w"] + 2 * g, layout["h"] + 2 * g
        img = self.Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = self.ImageDraw.Draw(img)
        acc = _hex(card.accent)

        def at(x, y):
            return (x + g, y + g)

        icon = chr(ICONS.get(card.icon, ICONS["info"]))
        if layout["compact"]:
            d.text(at(*layout["icon_xy"]), icon, font=self.font("icon_pill"), fill=acc + (255,), anchor="lm")
            if not card.clock_text:
                d.text(at(*layout["main_xy"]), layout["main"], font=self.font("pill"), fill=TEXT + (255,), anchor="lm")
            if layout["label"]:
                self._tracked(d, at(*layout["label_xy"]), layout["label"], "pill_label", MUTED + (255,), 1.2)
            self._content[key] = img
            return img

        d.text(at(*layout["icon_xy"]), icon, font=self.font("icon"), fill=acc + (255,), anchor="mm")
        self._tracked(d, at(*layout["title_xy"]), layout["title"], "title", acc + (255,), 1.6)
        # Hairline divider that fades out to the right.
        dy = layout["divider_y"] + g
        x0, x1 = g + layout["pad"], g + layout["w"] - layout["pad"]
        for i, x in enumerate(range(int(x0), int(x1))):
            fade = 1.0 - i / max(1, x1 - x0)
            d.point((x, dy), fill=EDGE + (int(40 + 150 * fade ** 1.6),))
        d.line([(x0, dy), (x0 + self.px(14), dy)], fill=acc + (230,))

        hero = layout.get("hero")
        if hero and not hero["clock"]:
            d.text(at(*hero["xy"]), hero["text"], font=self.font("hero"), fill=TEXT + (255,), anchor="lt")
        side = layout.get("side")
        if side and side["lines"]:
            total = sum(self.line_h(role) for _, role, _ in side["lines"])
            y = side["mid"] - total / 2
            for text, role, color in side["lines"]:
                d.text(at(side["x"], y), text, font=self.font(role), fill=color + (255,), anchor="lt")
                y += self.line_h(role)
        if layout.get("subtitle"):
            text, xy = layout["subtitle"]
            d.text(at(*xy), text, font=self.font("subtitle"), fill=TEXT + (255,), anchor="lt")
        if layout.get("inset_box"):
            x0b, y0b, x1b, y1b = layout["inset_box"]
            d.rounded_rectangle((x0b + g, y0b + g, x1b + g, y1b + g), radius=self.px(5), fill=(3, 6, 12, 170),
                                outline=EDGE + (120,))
        body = layout.get("body")
        if body:
            role = layout["body_role"]
            color = (TEXT if role == "caption" else (226, 220, 255) if role == "mono" else (208, 216, 228)) + (255,)
            x, y = body["xy"]
            for line in body["lines"]:
                d.text(at(x, y), line, font=self.font(role), fill=color, anchor="lt")
                y += body["lh"]
        for row in layout.get("metrics", []):
            y = row["y"]
            d.text(at(layout["pad"], y), row["label"], font=self.font("metric"), fill=SOFT + (255,), anchor="lt")
            d.text(at(layout["w"] - layout["pad"], y), row["value"], font=self.font("metric_value"),
                   fill=TEXT + (255,), anchor="rt")
            by = y + self.px(18)
            bx0, bx1 = layout["pad"], layout["w"] - layout["pad"]
            bh = max(2, self.px(4))
            d.rounded_rectangle((bx0 + g, by + g, bx1 + g, by + bh + g), radius=bh // 2, fill=TRACK + (255,))
            fill_x = bx0 + (bx1 - bx0) * row["frac"]
            if fill_x - bx0 >= bh:
                d.rounded_rectangle((bx0 + g, by + g, fill_x + g, by + bh + g), radius=bh // 2, fill=acc + (255,))
        footer = layout.get("footer")
        if footer:
            x, y = footer["xy"]
            if footer["icon"]:
                d.text(at(x + self.px(6), y + self.px(6)), chr(ICONS[footer["icon"]]), font=self.font("icon_small"),
                       fill=acc + (220,), anchor="mm")
                x += self.px(18)
            self._tracked(d, at(x, y + self.px(6)), footer["text"], "meta", MUTED + (255,), 1.2)
        self._content[key] = img
        return img

    def _dynamic(self, card, layout, img, now, ca):
        """Per-frame pieces: clock, ring, progress hairline, header meta, live/rec dot."""
        g = self.g
        d = self.ImageDraw.Draw(img)
        acc = _hex(card.accent)
        a = int(255 * ca)
        if a <= 0:
            return
        if layout["compact"]:
            if card.clock_text:
                x, y = layout["main_xy"]
                d.text((x + g, y + g), card.clock_text, font=self.font("pill"), fill=TEXT + (a,), anchor="lm")
            badge = layout.get("badge")
            if badge:
                x, y, size = badge
                if card.countdown_s > 0:
                    sprite = self.ring(size, card.remaining / max(0.1, card.total), card.accent)
                    self._paste(img, sprite, x + g, y + g, ca)
                else:
                    pulse = 0.55 + 0.45 * math.sin(now * 4.0)
                    sprite = self.dot(max(2, self.px(3)), acc)
                    self._paste(img, sprite, x + g + size // 2 - sprite.width // 2,
                                y + g + size // 2 - sprite.height // 2, ca * pulse)
            return
        mx, my = layout["meta_xy"]
        if now - card.copied_at < 1.1:
            meta, color = "COPIED", acc
        elif card.hovered and card.url:
            meta, color = "OPEN ›", acc
        elif card.hovered and card.copy_text:
            meta, color = "COPY", acc
        elif card.count_up:
            meta, color = "LIVE", acc
        elif card.finished:
            meta, color = "DONE", acc
        else:
            meta, color = card.stamp, MUTED
        self._tracked(d, (mx + g, my + g), meta, "meta", color + (a,), 1.2, anchor="rm")
        if card.count_up:
            pulse = 0.5 + 0.5 * math.sin(now * 4.0)
            sprite = self.dot(max(2, self.px(2.5)), acc)
            tw = self.text_w(meta, "meta", 1.2)
            self._paste(img, sprite, int(mx + g - tw - self.px(9) - sprite.width / 2),
                        int(my + g - sprite.height / 2), ca * pulse)
        hero = layout.get("hero")
        if hero and hero["clock"]:
            x, y = hero["xy"]
            color = acc if card.finished else TEXT
            d.text((x + g, y + g), card.clock_text, font=self.font("hero"), fill=color + (a,), anchor="lt")
        if layout.get("ring"):
            x, y, size = layout["ring"]
            frac = 1.0 if card.finished else card.remaining / max(0.1, card.total)
            self._paste(img, self.ring(size, frac, card.accent, done=card.finished), x + g, y + g, ca)
        if layout.get("bar") or card.finished:
            x0, x1 = g + layout["pad"], g + layout["w"] - layout["pad"]
            y = g + layout["h"] - self.px(7)
            th = max(1, self.px(1.5))
            d.rectangle((x0, y, x1, y + th - 1), fill=TRACK + (a,))
            fx = x0 + (x1 - x0) * card.progress
            if fx > x0 + 1:
                d.rectangle((x0, y, fx, y + th - 1), fill=acc + (a,))
                head = self.dot(max(1, self.px(1.5)), acc)
                self._paste(img, head, int(fx - head.width / 2), int(y + th / 2 - head.height / 2), ca * 0.9)

    def _paste(self, img, sprite, x, y, alpha=1.0):
        if alpha <= 0.01:
            return
        if alpha < 0.99:
            sprite = sprite.copy()
            sprite.putalpha(sprite.getchannel("A").point(lambda v: int(v * alpha)))
        img.alpha_composite(sprite, (int(round(x)), int(round(y))))

    # ----------------------------------------------------------------- frame
    def frame(self, card, now):
        """The card's full RGBA image (with glow margin) for its current animation state."""
        Image = self.Image
        w, h = max(8, int(round(card.w))), max(8, int(round(card.h)))
        layout = self.layout(card, card.compact and not card.hovered)
        glow, body, mask = self.chrome(w, h, card.accent)
        g = self.g
        W, H = w + 2 * g, h + 2 * g
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        k = 0.55 + 0.45 * card.glow + 0.9 * card.flash
        img.alpha_composite(self.scaled_glow((w, h, card.accent), glow, k))
        img.alpha_composite(body)

        morph = abs(w - layout["w"]) + abs(h - layout["h"])
        ca = card.content_alpha * max(0.0, 1.0 - morph / max(1.0, self.px(28)))
        if ca > 0.01:
            layer = self.content(card, layout).copy()
            self._dynamic(card, layout, layer, now, 1.0)
            if layer.size != (W, H):
                canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                canvas.alpha_composite(layer.crop((0, 0, min(W, layer.width), min(H, layer.height))))
                layer = canvas
            alpha = layer.getchannel("A")
            if ca < 0.99:
                alpha = alpha.point(lambda v: int(v * ca))
            if morph:
                alpha = self.ImageChops.multiply(alpha, mask)
            layer.putalpha(alpha)
            img.alpha_composite(layer)

        if 0.0 < card.scan < 1.0:
            band = self.band(w, card.accent)
            sweep = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            top = int(g + card.scan * h - band.height / 2)
            sweep.alpha_composite(band, (g, max(0, min(H - band.height, top))))
            sweep.putalpha(self.ImageChops.multiply(sweep.getchannel("A"), mask))
            img.alpha_composite(sweep)

        if card.reveal_x < 0.999 or card.reveal_y < 0.999:
            img = self._reveal(img, card, W, H)
        return img

    def _reveal(self, img, card, W, H):
        """Projector-beam clip: a bright line opens from the centre, then the card unfolds from it."""
        Image, d_line = self.Image, max(1, self.px(1))
        cx, cy = W / 2.0, H / 2.0
        hw = max(1.0, card.reveal_x * W / 2.0)
        hh = max(d_line / 2.0, card.reveal_y * H / 2.0)
        box = (int(cx - hw), int(cy - hh), int(math.ceil(cx + hw)), int(math.ceil(cy + hh)))
        out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        if box[3] - box[1] >= 2:
            out.paste(img.crop(box), box[:2])
        acc = _hex(card.accent)
        beam = (1.0 - card.reveal_y) ** 0.6
        d = self.ImageDraw.Draw(out)
        inset_x = self.g * card.reveal_x
        bx0, bx1 = box[0] + inset_x, box[2] - inset_x
        if bx1 > bx0 and beam > 0.02:
            g = self.g
            for y in {max(g, min(H - g - d_line, box[1])), max(g, min(H - g - d_line, box[3] - d_line))}:
                d.rectangle((bx0, y - d_line, bx1, y + d_line), fill=acc + (int(70 * beam),))
                d.rectangle((bx0, y, bx1, y + d_line - 1), fill=acc + (int(240 * beam),))
        return out


# ----------------------------------------------------------------------------------- Win32 layered windows
class _Win32Host:
    """Per-card WS_EX_LAYERED popup windows fed with premultiplied BGRA frames (UpdateLayeredWindow)."""

    WS_EX = 0x00080000 | 0x00000080 | 0x00000008 | 0x08000000  # LAYERED | TOOLWINDOW | TOPMOST | NOACTIVATE

    def __init__(self, on_hover, on_click, on_dismiss):
        import ctypes
        from ctypes import wintypes as wt
        self.ctypes, self.wt = ctypes, wt
        self.on_hover, self.on_click, self.on_dismiss = on_hover, on_click, on_dismiss
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32")
        kernel32 = ctypes.WinDLL("kernel32")
        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", self.WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
                        ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                        ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                        ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                        ("biClrImportant", wt.DWORD)]

        class BITMAPINFO(ctypes.Structure):
            _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

        class TRACKMOUSEEVENT(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("dwFlags", wt.DWORD), ("hwndTrack", wt.HWND),
                        ("dwHoverTime", wt.DWORD)]

        self.BITMAPINFO, self.BLENDFUNCTION, self.TRACKMOUSEEVENT = BITMAPINFO, BLENDFUNCTION, TRACKMOUSEEVENT
        u, gdi = self.user32, self.gdi32
        u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.DefWindowProcW.restype = LRESULT
        u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        u.RegisterClassExW.restype = wt.ATOM
        u.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
        u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        u.CreateWindowExW.restype = wt.HWND
        u.DestroyWindow.argtypes = [wt.HWND]
        u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
                                          wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF,
                                          ctypes.POINTER(BLENDFUNCTION), wt.DWORD]
        u.UpdateLayeredWindow.restype = wt.BOOL
        u.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
        u.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
        u.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]
        u.LoadCursorW.argtypes = [wt.HINSTANCE, wt.LPVOID]
        u.LoadCursorW.restype = wt.HANDLE
        u.MsgWaitForMultipleObjects.argtypes = [wt.DWORD, wt.LPVOID, wt.BOOL, wt.DWORD, wt.DWORD]
        u.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, wt.LPVOID, wt.UINT]
        gdi.CreateCompatibleDC.argtypes = [wt.HDC]
        gdi.CreateCompatibleDC.restype = wt.HDC
        gdi.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT,
                                         ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
        gdi.CreateDIBSection.restype = wt.HBITMAP
        gdi.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        gdi.SelectObject.restype = wt.HGDIOBJ
        gdi.DeleteObject.argtypes = [wt.HGDIOBJ]
        gdi.DeleteDC.argtypes = [wt.HDC]
        kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wt.HMODULE

        self.hinst = kernel32.GetModuleHandleW(None)
        self.class_name = f"EpsilonHudCard{id(self):x}"
        self._proc = self.WNDPROC(self._wndproc)  # must outlive every window of this class
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = self.hinst
        wc.hCursor = u.LoadCursorW(None, ctypes.c_void_p(32649))  # IDC_HAND
        wc.lpszClassName = self.class_name
        if not u.RegisterClassExW(ctypes.byref(wc)):
            raise OSError(f"RegisterClassExW failed ({ctypes.get_last_error()})")
        self.windows = {}   # card_id -> dict(hwnd, memdc, bitmap, bits, size, shown)
        self.by_hwnd = {}
        self._tracking = set()

    # ----------------------------------------------------------------- window procedure
    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            cid = self.by_hwnd.get(hwnd)
            if msg == 0x0021:  # WM_MOUSEACTIVATE -> MA_NOACTIVATE: clicking never steals focus
                return 3
            if cid is not None:
                if msg == 0x0200:  # WM_MOUSEMOVE
                    if hwnd not in self._tracking:
                        tme = self.TRACKMOUSEEVENT(self.ctypes.sizeof(self.TRACKMOUSEEVENT), 0x00000002, hwnd, 0)
                        self.user32.TrackMouseEvent(self.ctypes.byref(tme))
                        self._tracking.add(hwnd)
                        self.on_hover(cid, True)
                    return 0
                if msg == 0x02A3:  # WM_MOUSELEAVE
                    self._tracking.discard(hwnd)
                    self.on_hover(cid, False)
                    return 0
                if msg == 0x0202:  # WM_LBUTTONUP
                    self.on_click(cid)
                    return 0
                if msg == 0x0205:  # WM_RBUTTONUP
                    self.on_dismiss(cid)
                    return 0
        except Exception:
            log.debug("HUD card window message failed", exc_info=True)
        return self.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ----------------------------------------------------------------- windows
    def work_area(self):
        rect = self.wt.RECT()
        if self.user32.SystemParametersInfoW(0x0030, 0, self.ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            return rect.left, rect.top, rect.right, rect.bottom
        return 0, 0, self.user32.GetSystemMetrics(0), self.user32.GetSystemMetrics(1)

    def _ensure(self, cid, size):
        win = self.windows.get(cid)
        if win is None:
            hwnd = self.user32.CreateWindowExW(self.WS_EX, self.class_name, "Epsilon HUD", 0x80000000,  # WS_POPUP
                                               0, 0, size[0], size[1], None, None, self.hinst, None)
            if not hwnd:
                raise OSError(f"CreateWindowExW failed ({self.ctypes.get_last_error()})")
            win = {"hwnd": hwnd, "memdc": self.gdi32.CreateCompatibleDC(None), "bitmap": None, "old": None,
                   "bits": None, "size": (0, 0), "shown": False}
            self.windows[cid] = win
            self.by_hwnd[hwnd] = cid
        if win["size"] != size:
            info = self.BITMAPINFO()
            info.bmiHeader.biSize = self.ctypes.sizeof(info.bmiHeader)
            info.bmiHeader.biWidth, info.bmiHeader.biHeight = size[0], -size[1]  # top-down rows
            info.bmiHeader.biPlanes, info.bmiHeader.biBitCount = 1, 32
            bits = self.ctypes.c_void_p()
            bitmap = self.gdi32.CreateDIBSection(win["memdc"], self.ctypes.byref(info), 0,
                                                 self.ctypes.byref(bits), None, 0)
            if not bitmap or not bits.value:
                raise OSError("CreateDIBSection failed")
            old = self.gdi32.SelectObject(win["memdc"], bitmap)
            if win["bitmap"]:
                self.gdi32.DeleteObject(win["bitmap"])
            elif old:
                win["old"] = old
            win.update(bitmap=bitmap, bits=bits.value, size=size)
        return win

    def update(self, cid, image, x, y, alpha=255):
        """Pushes a new frame (PIL RGBA) or, with image=None, just moves/fades the existing one."""
        win = self.windows.get(cid)
        if image is not None:
            win = self._ensure(cid, image.size)
            data = image.convert("RGBa").tobytes("raw", "BGRa")  # premultiplied BGRA for ULW_ALPHA
            self.ctypes.memmove(win["bits"], data, len(data))
        if win is None:
            return
        ct, wt = self.ctypes, self.wt
        blend = self.BLENDFUNCTION(0, 0, max(0, min(255, int(alpha))), 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        self.user32.UpdateLayeredWindow(win["hwnd"], None, ct.byref(wt.POINT(int(x), int(y))),
                                        ct.byref(wt.SIZE(*win["size"])), win["memdc"], ct.byref(wt.POINT(0, 0)),
                                        0, ct.byref(blend), 0x00000002)  # ULW_ALPHA
        if not win["shown"]:
            self.user32.ShowWindow(win["hwnd"], 4)  # SW_SHOWNOACTIVATE
            win["shown"] = True

    def destroy(self, cid):
        win = self.windows.pop(cid, None)
        if win is None:
            return
        self.by_hwnd.pop(win["hwnd"], None)
        self._tracking.discard(win["hwnd"])
        self.user32.DestroyWindow(win["hwnd"])
        if win["old"]:
            self.gdi32.SelectObject(win["memdc"], win["old"])
        if win["bitmap"]:
            self.gdi32.DeleteObject(win["bitmap"])
        self.gdi32.DeleteDC(win["memdc"])

    def pump(self):
        msg = self.wt.MSG()
        while self.user32.PeekMessageW(self.ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
            self.user32.TranslateMessage(self.ctypes.byref(msg))
            self.user32.DispatchMessageW(self.ctypes.byref(msg))

    def wait(self, ms):
        self.user32.MsgWaitForMultipleObjects(0, None, False, int(ms), 0x04FF)  # QS_ALLINPUT

    def close(self):
        for cid in list(self.windows):
            self.destroy(cid)
        self.user32.UnregisterClassW(self.class_name, self.hinst)


def _dpi_scale():
    """Makes the HUD thread per-monitor DPI aware (crisp text, orb unaffected) and returns DPI / 96."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        return max(1.0, user32.GetDpiForSystem() / 96.0)
    except Exception:
        return 1.0


def _copy_to_clipboard(text):
    try:
        import pyperclip
        pyperclip.copy(text)
        return
    except Exception:
        pass
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        log.debug("HUD card copy failed", exc_info=True)


class HudOverlay:
    """Supervisor-side owner of the HUD thread. show()/clear()/close() are safe from any thread."""

    def __init__(self, config, suppress_check=None):
        self.enabled = bool(getattr(config, "hud_cards_enabled", True))
        self.position = getattr(config, "hud_card_position", "top_right")
        self.default_ttl = float(getattr(config, "hud_card_duration_s", getattr(config, "hud_card_seconds", 8)))
        orb_corner = getattr(config, "orb_corner", "top_right")
        orb_size = int(getattr(config, "orb_size", 18) or 18)
        top_margin = (SCREEN_MARGIN + orb_size + 18) if (self.position == orb_corner and self.position.startswith("top")) else SCREEN_MARGIN
        self.manager = HudCardManager(position=self.position, default_ttl=self.default_ttl, top_margin=top_margin)
        self.suppress_check = suppress_check
        self._inbox = queue.Queue()
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if not self.enabled or self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, daemon=True, name="epsilon-hud-cards")
        self._thread.start()
        return self

    def show(self, payload, force=False):
        if not self.enabled or not isinstance(payload, dict):
            return
        if not force and self.suppress_check is not None:
            try:
                if self.suppress_check():
                    return
            except Exception:
                pass
        self._inbox.put(("show", payload))

    def clear(self, card_id=None):
        if self.enabled:
            self._inbox.put(("dismiss", card_id))

    def close(self):
        self._stop.set()
        self._inbox.put(("quit", None))
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _drain(self):
        """Applies queued commands. Returns False when asked to quit."""
        while True:
            try:
                kind, payload = self._inbox.get_nowait()
            except queue.Empty:
                return True
            if kind == "quit":
                return False
            if kind == "dismiss":
                self.manager.dismiss(payload)
            elif kind == "show":
                try:
                    self.manager.push(**card_payload(payload, self.default_ttl))
                except Exception:
                    log.debug("Bad HUD card payload", exc_info=True)

    def _on_click(self, card_id):
        action = self.manager.click(card_id)
        if action.get("open"):
            import webbrowser
            threading.Thread(target=webbrowser.open, args=(action["open"],), daemon=True).start()
        elif action.get("copy"):
            _copy_to_clipboard(action["copy"])

    def _run(self):
        try:
            scale = _dpi_scale()
            renderer = CardRenderer(scale)
            host = _Win32Host(self.manager.set_hovered, self._on_click, self.manager.dismiss)
        except Exception as exc:
            log.info("HUD cards unavailable: %s", exc)
            return
        self.manager.scale = scale
        self.manager.measure = renderer.measure
        drawn = {}  # card_id -> (image signature, position signature)
        last = time.monotonic()
        try:
            while not self._stop.is_set():
                host.pump()
                if not self._drain():
                    break
                now = time.monotonic()
                active = self.manager.tick(now - last, now=now)
                last = now
                live = {c.card_id for c in active}
                for cid in [cid for cid in drawn if cid not in live]:
                    host.destroy(cid)
                    drawn.pop(cid, None)
                animating = False
                left, top, right, bottom = host.work_area()
                for card in active:
                    try:
                        animating |= self._present(card, renderer, host, drawn, now, (left, top, right, bottom))
                    except Exception:
                        log.debug("HUD card frame failed", exc_info=True)
                host.wait(16 if animating else (33 if active else 100))
        except Exception:
            log.exception("HUD card loop stopped")
        finally:
            try:
                host.close()
            except Exception:
                pass

    def _present(self, card, renderer, host, drawn, now, area):
        """Draws one card if its look changed, moves it if its place changed. Returns True while animating."""
        left, top, right, bottom = area
        g = renderer.g
        w, h = int(round(card.w)), int(round(card.h))
        margin = SCREEN_MARGIN * renderer.s
        if card.lane == "caption":
            x = (left + right) / 2.0 - w / 2.0
            y = bottom - card.y_pos - h
        else:
            x = right - margin - w + card.offset_x if self.position.endswith("right") else left + margin + card.offset_x
            y = top + card.y_pos if self.position.startswith("top") else bottom - card.y_pos - h
        pos = (int(round(x)) - g, int(round(y)) - g, int(round(card.alpha * 255)))
        moving = card.phase != "visible" or abs(card.y_vel) > 0.01 or abs(card.w_vel) > 0.01 or abs(card.h_vel) > 0.01
        live_bits = (card.clock_text, int(card.progress * w), card.count_up and int(now * 20)) if card.phase == "visible" else ()
        look = (card.phase, card.version, w, h, round(card.reveal_x, 3), round(card.reveal_y, 3),
                round(card.content_alpha, 2), round(card.scan, 3), round(card.glow, 2), round(card.flash, 2),
                card.hovered, card.compact, now - card.copied_at < 1.1, live_bits)
        prev = drawn.get(card.card_id)
        if prev is None or prev[0] != look:
            host.update(card.card_id, renderer.frame(card, now), pos[0], pos[1], pos[2])
        elif prev[1] != pos:
            host.update(card.card_id, None, pos[0], pos[1], pos[2])
        drawn[card.card_id] = (look, pos)
        return moving or card.glow not in (0.0, 1.0) and abs(card.glow - round(card.glow)) > 0.01 or card.flash > 0


# ----------------------------------------------------------------------------------- preview
DEMO_CARDS = (
    {"kind": "weather", "title": "Manila", "hero": "31°", "subtitle": "Partly cloudy",
     "footer": "H 33° · L 26° · Rain 40%", "body": ""},
    {"kind": "timer", "title": "Laundry", "body": "Laundry", "countdown_s": 95, "card_id": "timer:laundry",
     "compact_after": 5},
    {"kind": "system", "title": "System Resources", "body": "",
     "metrics": [["chrome", 0.31, "4.9 GB"], ["ollama · VRAM", 0.62, "5.0 GB"], ["Code", 0.12, "1.9 GB"]]},
    {"kind": "source", "title": "Fact check", "url": "https://en.wikipedia.org/wiki/Transmission_Control_Protocol",
     "body": "TCP opens a connection with a three-way handshake: SYN, SYN-ACK, then ACK."},
    {"kind": "code", "title": "Snippet", "copy_text": "for i in range(3):\n    print(i)",
     "body": "for i in range(3):\n    print(i)"},
    {"kind": "record", "title": "Screen Recorder", "subtitle": "Recording desktop", "count_up": True,
     "card_id": "recorder", "compact_after": 4},
    {"kind": "caption", "title": "Interpreter · EN → TL", "subtitle": "Where is the train station?",
     "body": "Nasaan ang istasyon ng tren?", "card_id": "caption"},
)


def render_preview(folder, scale=1.0):
    """Writes settled PNG renders of the demo cards (for design review without a live session)."""
    from pathlib import Path
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    renderer = CardRenderer(scale)
    paths = []
    for i, payload in enumerate(DEMO_CARDS):
        mgr = HudCardManager(measure=renderer.measure, scale=scale, clock=lambda: 0.0)
        cid = mgr.push(**card_payload(payload))
        mgr.tick(1.0, now=1.0)
        for step in range(40):
            mgr.tick(0.05, now=1.0 + step * 0.05)
        for compact in (False, True):
            card = mgr.find(cid)
            if compact and not card.pinned:
                continue
            card.compact, card.w, card.h = compact, *renderer.measure(card, compact)
            path = out / f"card_{i}_{card.kind}{'_compact' if compact else ''}.png"
            bg = renderer.Image.new("RGBA", (int(card.w) + 2 * renderer.g, int(card.h) + 2 * renderer.g),
                                    (52, 62, 76, 255))
            bg.alpha_composite(renderer.frame(card, 2.0))
            bg.save(path)
            paths.append(path)
    return paths


def _demo():
    """`python -m epsilon.hud_cards` shows the demo cards live; `--png DIR` writes renders instead."""
    import sys
    from types import SimpleNamespace
    if "--png" in sys.argv:
        folder = sys.argv[sys.argv.index("--png") + 1]
        for path in render_preview(folder, scale=_dpi_scale()):
            print(path)
        return
    logging.basicConfig(level=logging.DEBUG)
    overlay = HudOverlay(SimpleNamespace(hud_cards_enabled=True, hud_card_position="top_right",
                                         hud_card_duration_s=10.0)).start()
    for payload in DEMO_CARDS:
        overlay.show(dict(payload))
        time.sleep(0.7)
    time.sleep(6)
    overlay.show({"kind": "caption", "title": "Interpreter · EN → TL", "card_id": "caption",
                  "subtitle": "Thank you very much, see you tomorrow at the office.",
                  "body": "Maraming salamat, kita tayo bukas sa opisina."})
    time.sleep(14)
    overlay.close()


if __name__ == "__main__":
    _demo()
