"""Skydive-style click-through Win32 on-screen visual annotations overlay (0 MB VRAM).

Draws tight per-annotation layered windows (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`)
with true per-pixel alpha (`UpdateLayeredWindow` / `ULW_ALPHA`):
- `box` / `target`: glowing corner reticle brackets + optional floating pill label around a UI target.
- `ripple`: expanding concentric click ring at (x, y) the moment Epsilon clicks.
- `point` / `guide`: pulsing crosshair reticle + callout label for "show me where X is".

Mouse clicks pass straight through (`WS_EX_TRANSPARENT`), focus is never stolen, multi-monitor
coordinates work natively, and fullscreen apps suppress rendering via `suppress_check`.
"""
from __future__ import annotations

from dataclasses import dataclass
import itertools
import logging
import math
import queue
import threading
import time

log = logging.getLogger("epsilon")

_IDS = itertools.count(1)

PALETTE = {
    "amber": (235, 175, 48),
    "gold": (255, 207, 93),
    "cyan": (56, 189, 248),
    "emerald": (52, 211, 153),
    "rose": (244, 63, 94),
}
MAX_ANNOTATIONS = 10


@dataclass
class Annotation:
    ann_id: str
    kind: str  # "box" | "target" | "ripple" | "point" | "guide" | "circle" | "arrow" | "step" | "label"
    created_at: float
    duration_s: float = 2.0
    box: tuple[int, int, int, int] | None = None  # (x1, y1, x2, y2)
    point: tuple[int, int] | None = None          # (x, y) — also arrow tip
    start: tuple[int, int] | None = None          # arrow tail (x1, y1)
    radius: int = 34                              # circle radius
    step: int = 0                                 # numbered badge K
    label: str = ""
    color: str = "amber"

    def progress(self, now: float) -> float:
        return max(0.0, (now - self.created_at) / max(0.1, self.duration_s))

    def expired(self, now: float) -> bool:
        return now >= self.created_at + self.duration_s


def normalize_payload(payload: dict) -> dict:
    """Validates and normalizes an IPC annotation payload into Annotation kwargs."""
    if not isinstance(payload, dict):
        return {}
    kind = str(payload.get("kind") or "box").strip().lower()
    if kind not in ("box", "target", "ripple", "point", "guide", "circle", "arrow", "step", "label"):
        kind = "box"
    box = payload.get("box")
    if box is not None and len(box) == 4:
        x1, y1, x2, y2 = (int(round(float(v))) for v in box)
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        box = (x1, y1, max(x1 + 12, x2), max(y1 + 12, y2))
    else:
        box = None
    point = payload.get("point")
    if point is not None and len(point) == 2:
        point = (int(round(float(point[0]))), int(round(float(point[1]))))
    else:
        point = None
    start = payload.get("start")
    if start is not None and len(start) == 2:
        start = (int(round(float(start[0]))), int(round(float(start[1]))))
    else:
        start = None
    if box is None and point is None:
        return {}
    if point is None and box is not None:
        point = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
    if kind == "arrow" and start is None and point is not None:
        start = (max(0, point[0] - 90), max(0, point[1] - 70))
    try:
        radius = max(12, min(260, int(round(float(payload.get("radius") or 34)))))
    except (TypeError, ValueError):
        radius = 34
    try:
        step = max(0, min(99, int(payload.get("step") or 0)))
    except (TypeError, ValueError):
        step = 0
    guide_kinds = ("point", "guide", "circle", "arrow", "step", "label")
    default_dur = 0.55 if kind == "ripple" else (5.5 if kind in guide_kinds else 2.2)
    try:
        duration_s = max(0.2, min(20.0, float(payload.get("duration_s") or default_dur)))
    except (TypeError, ValueError):
        duration_s = default_dur
    color = str(payload.get("color") or ("cyan" if kind in guide_kinds else "amber")).lower()
    if color not in PALETTE:
        color = "amber"
    label = " ".join(str(payload.get("label") or "").split())[:46]
    ann_id = str(payload.get("ann_id") or "").strip()[:48]
    return {
        "ann_id": ann_id,
        "kind": kind,
        "box": box,
        "point": point,
        "start": start,
        "radius": radius,
        "step": step,
        "label": label,
        "color": color,
        "duration_s": duration_s,
    }


class AnnotationManager:
    """Headless state manager for active screen annotations (60 FPS lifecycle, zero Win32 dependency)."""

    def __init__(self, clock=time.monotonic, max_items: int = MAX_ANNOTATIONS):
        self.clock = clock
        self.max_items = max(1, int(max_items))
        self._lock = threading.RLock()
        self.items: dict[str, Annotation] = {}

    def add(self, payload: dict) -> str | None:
        clean = normalize_payload(payload)
        if not clean:
            return None
        now = self.clock()
        ann_id = clean.pop("ann_id") or f"ann-{next(_IDS)}"
        ann = Annotation(ann_id=ann_id, created_at=now, **clean)
        with self._lock:
            self.items[ann_id] = ann
            while len(self.items) > self.max_items:
                oldest = min(self.items.values(), key=lambda a: a.created_at)
                self.items.pop(oldest.ann_id, None)
        return ann_id

    def clear(self, ann_id: str | None = None) -> list[str]:
        with self._lock:
            if ann_id is None:
                removed = list(self.items.keys())
                self.items.clear()
                return removed
            removed = [k for k in list(self.items) if k == ann_id or (ann_id.endswith("*") and k.startswith(ann_id[:-1]))]
            for k in removed:
                self.items.pop(k, None)
            return removed

    def active(self, now: float | None = None) -> tuple[list[Annotation], list[str]]:
        """Prunes expired annotations and returns (live_list, expired_ids)."""
        now = self.clock() if now is None else now
        with self._lock:
            expired = [aid for aid, a in self.items.items() if a.expired(now)]
            for aid in expired:
                self.items.pop(aid, None)
            return list(self.items.values()), expired


def _load_font(size: int):
    from PIL import ImageFont
    for name in ("bahnschrift.ttf", "segoeuib.ttf", "segoeui.ttf", "arialbd.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_annotation(ann: Annotation, now: float):
    """Renders one annotation frame as (PIL RGBA Image, screen_x, screen_y). Pure Pillow, headless-safe."""
    from PIL import Image, ImageDraw

    p = min(1.0, ann.progress(now))
    col = PALETTE.get(ann.color, PALETTE["amber"])

    # Smooth fade-in (first 12%) and fade-out (last 22%)
    fade_in = min(1.0, p / 0.12) if p < 0.12 else 1.0
    fade_out = max(0.0, (1.0 - p) / 0.22) if p > 0.78 else 1.0
    alpha_mul = fade_in * fade_out

    if ann.kind == "ripple":
        cx, cy = ann.point or (0, 0)
        size = 96
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        mid = size // 2
        ease = 1.0 - (1.0 - p) ** 3
        r1 = int(round(6 + ease * 34))
        a1 = int(round(235 * (1.0 - p)))
        if a1 > 2:
            draw.ellipse((mid - r1, mid - r1, mid + r1, mid + r1), outline=(*col, a1), width=3)
        if p > 0.15:
            p2 = min(1.0, (p - 0.15) / 0.85)
            r2 = int(round(4 + (1.0 - (1.0 - p2) ** 2) * 24))
            a2 = int(round(170 * (1.0 - p2)))
            if a2 > 2:
                draw.ellipse((mid - r2, mid - r2, mid + r2, mid + r2), outline=(255, 240, 200, a2), width=2)
        dot_a = int(round(240 * max(0.0, 1.0 - p * 1.8)))
        if dot_a > 2:
            draw.ellipse((mid - 4, mid - 4, mid + 4, mid + 4), fill=(*col, dot_a))
        return img, cx - mid, cy - mid

    if ann.kind == "circle":
        cx, cy = ann.point or (0, 0)
        r = max(14, int(ann.radius or 34))
        pulse = 0.5 + 0.5 * math.sin((now - ann.created_at) * 6.0)
        label = ann.label.upper()
        font = _load_font(12)
        label_h = 28 if label else 0
        label_w = 0
        if label:
            tb = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), label, font=font)
            label_w = (tb[2] - tb[0]) + 20
        pad = 16
        w = max((r + pad) * 2, label_w + pad * 2)
        h = (r + pad) * 2 + label_h
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        ox, oy = w // 2, pad + label_h + r
        r_glow = int(round(r + 3 + pulse * 3))
        draw.ellipse((ox - r_glow, oy - r_glow, ox + r_glow, oy + r_glow),
                     outline=(*col, int(85 * alpha_mul)), width=4)
        draw.ellipse((ox - r, oy - r, ox + r, oy + r),
                     fill=(*col, int(20 * alpha_mul)), outline=(*col, int(235 * alpha_mul)), width=3)
        if label:
            px1 = (w - label_w) // 2
            py1 = 4
            draw.rounded_rectangle((px1, py1, px1 + label_w, py1 + 22), radius=5,
                                   fill=(10, 14, 20, int(228 * alpha_mul)),
                                   outline=(*col, int(220 * alpha_mul)), width=1)
            draw.text((px1 + 10, py1 + 4), label, font=font, fill=(248, 250, 252, int(250 * alpha_mul)))
        return img, cx - ox, cy - oy

    if ann.kind == "arrow":
        x2, y2 = ann.point or (0, 0)
        x1, y1 = ann.start or (x2 - 90, y2 - 70)
        pad = 26
        label = ann.label.upper()
        font = _load_font(12)
        label_w = 0
        if label:
            tb = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), label, font=font)
            label_w = (tb[2] - tb[0]) + 18
        min_x = min(x1, x2) - pad
        min_y = min(y1, y2) - pad
        max_x = max(x1, x2) + pad + label_w // 2
        max_y = max(y1, y2) + pad
        w = max(64, max_x - min_x)
        h = max(64, max_y - min_y)
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        lx1, ly1 = x1 - min_x, y1 - min_y
        lx2, ly2 = x2 - min_x, y2 - min_y
        # Slight perpendicular curve control point for a smooth teacher-style Bezier arrow
        dx, dy = lx2 - lx1, ly2 - ly1
        dist = max(1.0, math.hypot(dx, dy))
        bend = min(28.0, dist * 0.16)
        mx = (lx1 + lx2) * 0.5 - (dy / dist) * bend
        my = (ly1 + ly2) * 0.5 + (dx / dist) * bend
        pts = []
        steps = 20
        for i in range(steps + 1):
            t = i / steps
            omt = 1.0 - t
            px = omt * omt * lx1 + 2 * omt * t * mx + t * t * lx2
            py = omt * omt * ly1 + 2 * omt * t * my + t * t * ly2
            pts.append((px, py))
        draw.line(pts, fill=(*col, int(90 * alpha_mul)), width=7, joint="curve")
        draw.line(pts, fill=(*col, int(240 * alpha_mul)), width=3, joint="curve")
        # Arrowhead tangent from final curve segment
        tx, ty = pts[-1][0] - pts[-3][0], pts[-1][1] - pts[-3][1]
        ang = math.atan2(ty, tx)
        head = 13.0
        p_left = (lx2 - head * math.cos(ang - 0.45), ly2 - head * math.sin(ang - 0.45))
        p_right = (lx2 - head * math.cos(ang + 0.45), ly2 - head * math.sin(ang + 0.45))
        draw.polygon([(lx2, ly2), p_left, p_right], fill=(255, 245, 215, int(248 * alpha_mul)))
        if label:
            bx = max(4, min(w - label_w - 4, int(pts[steps // 2][0] - label_w // 2)))
            by = max(4, min(h - 26, int(pts[steps // 2][1] - 26)))
            draw.rounded_rectangle((bx, by, bx + label_w, by + 22), radius=5,
                                   fill=(10, 14, 20, int(228 * alpha_mul)),
                                   outline=(*col, int(220 * alpha_mul)), width=1)
            draw.text((bx + 9, by + 4), label, font=font, fill=(248, 250, 252, int(250 * alpha_mul)))
        return img, min_x, min_y

    if ann.kind == "step":
        cx, cy = ann.point or (0, 0)
        num_txt = str(ann.step or 1)
        label = ann.label.upper()
        font_num = _load_font(14)
        font_lbl = _load_font(12)
        label_w = 0
        if label:
            tb = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), label, font=font_lbl)
            label_w = (tb[2] - tb[0]) + 22
        pad_l = 26
        w = max(56, pad_l * 2 + label_w + 8)
        h = 56
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        ox, oy = pad_l, h // 2
        draw.ellipse((ox - 19, oy - 19, ox + 19, oy + 19), outline=(*col, int(95 * alpha_mul)), width=4)
        draw.ellipse((ox - 15, oy - 15, ox + 15, oy + 15),
                     fill=(12, 16, 24, int(238 * alpha_mul)), outline=(*col, int(248 * alpha_mul)), width=2)
        ntb = draw.textbbox((0, 0), num_txt, font=font_num)
        nw, nh = ntb[2] - ntb[0], ntb[3] - ntb[1]
        draw.text((ox - nw // 2 - ntb[0], oy - nh // 2 - ntb[1]), num_txt, font=font_num,
                  fill=(255, 248, 224, int(252 * alpha_mul)))
        if label:
            bx1 = ox + 20
            by1 = oy - 12
            bx2 = bx1 + label_w - 4
            by2 = oy + 12
            draw.rounded_rectangle((bx1, by1, bx2, by2), radius=5,
                                   fill=(10, 14, 20, int(230 * alpha_mul)),
                                   outline=(*col, int(220 * alpha_mul)), width=1)
            draw.text((bx1 + 9, by1 + 5), label, font=font_lbl, fill=(248, 250, 252, int(250 * alpha_mul)))
        return img, cx - ox, cy - oy

    if ann.kind == "label":
        cx, cy = ann.point or (0, 0)
        label = (ann.label or "NOTE").upper()
        font = _load_font(12)
        tb = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), label, font=font)
        tw, th = tb[2] - tb[0], tb[3] - tb[1]
        w, h = tw + 24, max(28, th + 14)
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle((2, 2, w - 3, h - 3), radius=6,
                               fill=(10, 14, 20, int(232 * alpha_mul)),
                               outline=(*col, int(225 * alpha_mul)), width=2)
        draw.text((12, (h - th) // 2 - tb[1]), label, font=font, fill=(248, 250, 252, int(250 * alpha_mul)))
        return img, cx - w // 2, cy - h // 2

    if ann.kind in ("point", "guide"):
        cx, cy = ann.point or (0, 0)
        pulse = 0.5 + 0.5 * math.sin((now - ann.created_at) * 7.0)
        label = ann.label.upper()
        font = _load_font(12)
        pad_l = 36
        label_w = 0
        if label:
            tb = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), label, font=font)
            label_w = (tb[2] - tb[0]) + 22
        w = max(84, pad_l * 2 + label_w)
        h = 84
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        ox, oy = pad_l, h // 2
        # Concentric pulsing reticle
        r_outer = int(round(18 + pulse * 5))
        draw.ellipse((ox - r_outer, oy - r_outer, ox + r_outer, oy + r_outer),
                     outline=(*col, int(110 * alpha_mul)), width=3)
        draw.ellipse((ox - 12, oy - 12, ox + 12, oy + 12),
                     fill=(10, 12, 16, int(150 * alpha_mul)),
                     outline=(*col, int(245 * alpha_mul)), width=2)
        # Crosshair ticks
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            draw.line((ox + dx * 15, oy + dy * 15, ox + dx * 22, oy + dy * 22),
                      fill=(*col, int(225 * alpha_mul)), width=2)
        draw.ellipse((ox - 3, oy - 3, ox + 3, oy + 3), fill=(255, 245, 220, int(250 * alpha_mul)))
        if label:
            bx1 = ox + 26
            by1 = oy - 12
            bx2 = bx1 + label_w - 6
            by2 = oy + 12
            draw.rounded_rectangle((bx1, by1, bx2, by2), radius=5,
                                   fill=(10, 14, 20, int(220 * alpha_mul)),
                                   outline=(*col, int(210 * alpha_mul)), width=1)
            draw.text((bx1 + 8, by1 + 5), label, font=font, fill=(245, 248, 252, int(245 * alpha_mul)))
        return img, cx - ox, cy - oy

    # Default: "box" / "target" corner-reticle highlight around (x1, y1, x2, y2)
    x1, y1, x2, y2 = ann.box or (ann.point[0] - 24, ann.point[1] - 18, ann.point[0] + 24, ann.point[1] + 18)
    pad = 14
    label = ann.label.upper()
    font = _load_font(12)
    label_h = 26 if label else 0
    label_w = 0
    if label:
        tb = ImageDraw.Draw(Image.new("RGBA", (1, 1))).textbbox((0, 0), label, font=font)
        label_w = (tb[2] - tb[0]) + 18

    bw = max(16, x2 - x1)
    bh = max(16, y2 - y1)
    win_w = max(bw + pad * 2, label_w + pad * 2)
    win_h = bh + pad * 2 + label_h
    img = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Box origin inside local canvas (label sits neatly above the box)
    lx1 = pad
    ly1 = pad + label_h
    lx2 = lx1 + bw
    ly2 = ly1 + bh

    pulse = 0.5 + 0.5 * math.sin((now - ann.created_at) * 6.5)
    # Soft translucent fill + outer glow
    draw.rounded_rectangle((lx1, ly1, lx2, ly2), radius=6,
                           fill=(*col, int((22 + 12 * pulse) * alpha_mul)))
    draw.rounded_rectangle((lx1 - 3, ly1 - 3, lx2 + 3, ly2 + 3), radius=8,
                           outline=(*col, int(72 * alpha_mul)), width=3)
    draw.rounded_rectangle((lx1, ly1, lx2, ly2), radius=6,
                           outline=(*col, int(195 * alpha_mul)), width=2)

    # Bright Jarvis corner reticle brackets
    arm = max(8, min(18, bw // 3, bh // 3))
    br_col = (255, 240, 196, int(250 * alpha_mul))
    for cx_b, cy_b, sx, sy in ((lx1, ly1, 1, 1), (lx2, ly1, -1, 1), (lx1, ly2, 1, -1), (lx2, ly2, -1, -1)):
        draw.line((cx_b, cy_b, cx_b + sx * arm, cy_b), fill=br_col, width=3)
        draw.line((cx_b, cy_b, cx_b, cy_b + sy * arm), fill=br_col, width=3)

    if label:
        px1 = lx1
        py1 = 4
        px2 = px1 + label_w
        py2 = py1 + 22
        draw.rounded_rectangle((px1, py1, px2, py2), radius=5,
                               fill=(10, 14, 20, int(228 * alpha_mul)),
                               outline=(*col, int(225 * alpha_mul)), width=1)
        draw.text((px1 + 9, py1 + 4), label, font=font, fill=(248, 250, 252, int(250 * alpha_mul)))

    return img, x1 - lx1, y1 - ly1


class _Win32AnnotHost:
    """Minimal click-through Win32 layered window host for screen annotations (`ULW_ALPHA`)."""

    WS_EX = 0x00080000 | 0x00000020 | 0x00000008 | 0x00000080 | 0x08000000  # LAYERED|TRANSPARENT|TOPMOST|TOOLWINDOW|NOACTIVATE

    def __init__(self):
        import ctypes
        from ctypes import wintypes as wt

        self.ct = ctypes
        self.wt = wt
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.kernel32 = ctypes.windll.kernel32
        self.user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        self.user32.DefWindowProcW.restype = ctypes.c_ssize_t

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", ctypes.c_void_p),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
                ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
            ]

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
            ]

        class BITMAPINFO(ctypes.Structure):
            _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]

        class BLENDFUNCTION(ctypes.Structure):
            _fields_ = [
                ("BlendOp", ctypes.c_byte), ("BlendFlags", ctypes.c_byte),
                ("SourceConstantAlpha", ctypes.c_byte), ("AlphaFormat", ctypes.c_byte),
            ]

        self.BITMAPINFO = BITMAPINFO
        self.BLENDFUNCTION = BLENDFUNCTION
        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        self._proc = WNDPROC(lambda h, m, w, l: self.user32.DefWindowProcW(h, m, w, l))
        self.hinst = self.kernel32.GetModuleHandleW(None)
        self.class_name = f"EpsilonAnnot_{id(self)}"
        wc = WNDCLASSEXW(cbSize=ctypes.sizeof(WNDCLASSEXW), lpfnWndProc=ctypes.cast(self._proc, ctypes.c_void_p),
                         hInstance=self.hinst, lpszClassName=self.class_name)
        if not self.user32.RegisterClassExW(ctypes.byref(wc)):
            raise OSError("RegisterClassExW failed for ScreenAnnotator")
        self.windows: dict[str, dict] = {}

    def _ensure(self, aid: str, size: tuple[int, int]):
        win = self.windows.get(aid)
        if win is None:
            hwnd = self.user32.CreateWindowExW(
                self.WS_EX, self.class_name, "Epsilon Annotator", 0x80000000,  # WS_POPUP
                0, 0, size[0], size[1], None, None, self.hinst, None
            )
            if not hwnd:
                raise OSError("CreateWindowExW failed for ScreenAnnotator")
            win = {"hwnd": hwnd, "memdc": self.gdi32.CreateCompatibleDC(None), "bitmap": None, "old": None,
                   "bits": None, "size": (0, 0), "shown": False}
            self.windows[aid] = win
        if win["size"] != size:
            info = self.BITMAPINFO()
            info.bmiHeader.biSize = self.ct.sizeof(info.bmiHeader)
            info.bmiHeader.biWidth, info.bmiHeader.biHeight = size[0], -size[1]
            info.bmiHeader.biPlanes, info.bmiHeader.biBitCount = 1, 32
            bits = self.ct.c_void_p()
            bmp = self.gdi32.CreateDIBSection(win["memdc"], self.ct.byref(info), 0, self.ct.byref(bits), None, 0)
            if not bmp or not bits.value:
                raise OSError("CreateDIBSection failed")
            old = self.gdi32.SelectObject(win["memdc"], bmp)
            if win["bitmap"]:
                self.gdi32.DeleteObject(win["bitmap"])
            elif old:
                win["old"] = old
            win.update(bitmap=bmp, bits=bits.value, size=size)
        return win

    def present(self, aid: str, image, x: int, y: int):
        win = self._ensure(aid, image.size)
        data = image.convert("RGBa").tobytes("raw", "BGRa")
        self.ct.memmove(win["bits"], data, len(data))
        blend = self.BLENDFUNCTION(0, 0, 255, 1)
        self.user32.UpdateLayeredWindow(
            win["hwnd"], None, self.ct.byref(self.wt.POINT(int(x), int(y))),
            self.ct.byref(self.wt.SIZE(*win["size"])), win["memdc"], self.ct.byref(self.wt.POINT(0, 0)),
            0, self.ct.byref(blend), 0x00000002,
        )
        if not win["shown"]:
            self.user32.ShowWindow(win["hwnd"], 4)  # SW_SHOWNOACTIVATE
            win["shown"] = True

    def destroy(self, aid: str):
        win = self.windows.pop(aid, None)
        if win is None:
            return
        self.user32.DestroyWindow(win["hwnd"])
        if win["old"]:
            self.gdi32.SelectObject(win["memdc"], win["old"])
        if win["bitmap"]:
            self.gdi32.DeleteObject(win["bitmap"])
        self.gdi32.DeleteDC(win["memdc"])

    def pump(self):
        msg = self.wt.MSG()
        while self.user32.PeekMessageW(self.ct.byref(msg), None, 0, 0, 1):
            self.user32.TranslateMessage(self.ct.byref(msg))
            self.user32.DispatchMessageW(self.ct.byref(msg))

    def close(self):
        for aid in list(self.windows):
            self.destroy(aid)
        self.user32.UnregisterClassW(self.class_name, self.hinst)


class ScreenAnnotator:
    """Thread-safe click-through screen annotation service running in the supervisor."""

    def __init__(self, suppress_check=None):
        self.manager = AnnotationManager()
        self._suppress_check = suppress_check
        self._queue: queue.Queue = queue.Queue(maxsize=32)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "ScreenAnnotator":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="epsilon-annotator")
        self._thread.start()
        return self

    def show(self, payload: dict):
        try:
            self._queue.put_nowait(("show", payload))
        except queue.Full:
            pass

    def clear(self, ann_id: str | None = None):
        try:
            self._queue.put_nowait(("clear", ann_id))
        except queue.Full:
            pass

    def close(self):
        self._stop.set()
        try:
            self._queue.put_nowait(("quit", None))
        except queue.Full:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _run(self):
        try:
            host = _Win32AnnotHost()
        except Exception as exc:
            log.debug("ScreenAnnotator Win32 host unavailable: %s", exc)
            return
        try:
            while not self._stop.is_set():
                # Drain queued commands
                while True:
                    try:
                        kind, data = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "quit":
                        return
                    if kind == "show" and isinstance(data, dict):
                        self.manager.add(data)
                    elif kind == "clear":
                        for aid in self.manager.clear(data):
                            host.destroy(aid)

                host.pump()
                now = time.monotonic()
                live, expired = self.manager.active(now)
                for aid in expired:
                    host.destroy(aid)

                suppressed = False
                if live and self._suppress_check is not None:
                    try:
                        suppressed = bool(self._suppress_check())
                    except Exception:
                        suppressed = False

                if suppressed:
                    for aid in list(host.windows):
                        host.destroy(aid)
                    self._stop.wait(0.15)
                    continue

                for ann in live:
                    try:
                        img, x, y = render_annotation(ann, now)
                        host.present(ann.ann_id, img, x, y)
                    except Exception:
                        log.debug("ScreenAnnotator render failed", exc_info=True)

                if live:
                    time.sleep(1 / 60)
                else:
                    try:
                        kind, data = self._queue.get(timeout=0.25)
                        if kind == "quit":
                            return
                        if kind == "show" and isinstance(data, dict):
                            self.manager.add(data)
                        elif kind == "clear":
                            for aid in self.manager.clear(data):
                                host.destroy(aid)
                    except queue.Empty:
                        pass
        finally:
            host.close()


if __name__ == "__main__":
    # Quick visual preview: python -m epsilon.annotator
    ann = ScreenAnnotator().start()
    ann.show({"kind": "box", "box": (420, 260, 680, 340), "label": "Clicking · Export", "color": "amber", "duration_s": 3.0})
    time.sleep(0.4)
    ann.show({"kind": "ripple", "point": (550, 300), "color": "amber", "duration_s": 0.6})
    time.sleep(0.3)
    ann.show({"kind": "step", "point": (720, 280), "step": 1, "label": "Open File Menu", "color": "amber", "duration_s": 3.2})
    ann.show({"kind": "arrow", "start": (620, 420), "point": (760, 380), "label": "Click Export", "color": "cyan", "duration_s": 3.2})
    ann.show({"kind": "circle", "point": (880, 340), "radius": 38, "label": "1080p Preset", "color": "cyan", "duration_s": 3.2})
    time.sleep(3.6)
    ann.close()
