"""Compact corner orb overlay for Epsilon (click-through, 4x supersampled, centered ε logo)."""
from __future__ import annotations
import math
import os
import pygame

KokoroTTSEngine = object  # Legacy annotation; rendering accepts the lightweight volume proxy.
current_state = "sleep"
is_hidden = False
_SLEEP_FLAG = True

ORB_CORNERS = ("top_right", "bottom_right", "top_left", "bottom_left")
DEFAULT_ORB_SIZE = 30
DEFAULT_CORNER = "top_right"
CORNER_MARGIN = 14
RENDER_SCALE = 4  # Supersample internally so a 30px ring + centered ε stays razor-sharp.

STATE_COLORS = {
    "idle": (235, 175, 48),
    "listening": (255, 207, 93),
    "thinking": (230, 120, 42),
    "speaking": (255, 232, 168),
    "booting": (235, 175, 48),
    "sleep": (64, 40, 17),
}


def set_state(state: str):
    global current_state
    current_state = state


def get_state() -> str:
    return current_state


def hide_ui_overlay():
    global is_hidden
    is_hidden = True


def show_ui_overlay():
    global is_hidden
    is_hidden = False


class HoverMotion:
    """Dynamic cursor-evasion motion: glides out of reach whenever the mouse approaches and returns home smoothly."""

    def __init__(self):
        self.destination = None
        self.clear_time = 0.0
        self.cooldown = 0.0

    def target(self, home, current, cursor, radius, bounds, dt):
        self.cooldown = max(0.0, self.cooldown - dt)
        near_home = math.dist(home, cursor) < radius + 44
        near_current = math.dist(current, cursor) < radius + 38
        touch_danger = math.dist(current, cursor) < radius + 26
        if self.destination is not None:
            self.clear_time = 0.0 if (near_home or near_current) else self.clear_time + dt
            if self.clear_time > 1.25:
                self.destination = None
                self.cooldown = 0.35
        if touch_danger or (near_current and self.cooldown == 0.0):
            left, top, right, bottom = bounds
            pad = radius + 12.0
            step = max(92.0, radius * 4.5)
            # Candidate escape points around home + direct repulsion vector away from cursor
            candidates = [
                (home[0] - step, home[1]),
                (home[0] + step, home[1]),
                (home[0], home[1] + step),
                (home[0], home[1] - step),
                (home[0] - step * 0.85, home[1] + step * 0.85),
                (home[0] + step * 0.85, home[1] + step * 0.85),
                (home[0] - step * 0.85, home[1] - step * 0.85),
                (home[0] + step * 0.85, home[1] - step * 0.85),
                (home[0] - step * 1.45, home[1]),
                (home[0], home[1] + step * 1.45),
            ]
            vx, vy = current[0] - cursor[0], current[1] - cursor[1]
            vlen = math.hypot(vx, vy)
            if vlen > 1.0:
                candidates.append((current[0] + (vx / vlen) * step, current[1] + (vy / vlen) * step))
            clamped = [
                (
                    max(left + pad, min(right - pad, x)),
                    max(top + pad, min(bottom - pad, y)),
                )
                for x, y in candidates
            ]
            # Pick the spot farthest from the cursor while gently preferring closeness to the home corner
            self.destination = max(
                clamped,
                key=lambda p: math.dist(p, cursor) - 0.18 * math.dist(p, home),
            )
            self.clear_time = 0.0
            self.cooldown = 0.18
        return self.destination or home


def glide(current, target, dt, *, fast: bool = False):
    distance = math.dist(current, target)
    rate = 14.0 if fast else 6.5
    max_speed = 1650.0 if fast else 720.0
    fraction = min(1.0 - math.exp(-rate * dt), max_speed * dt / max(distance, 1e-9))
    return tuple(a + (b - a) * fraction for a, b in zip(current, target, strict=False))


def _lerp(a, b, t):
    return a + (b - a) * t


def corner_origin(screen_w: int, screen_h: int, win_size: int, orb_size: int,
                  corner: str = DEFAULT_CORNER, margin: int = CORNER_MARGIN) -> tuple[float, float]:
    """Top-left window coordinates so the visible `orb_size` orb sits `margin` px from the screen corner."""
    pos = corner if corner in ORB_CORNERS else DEFAULT_CORNER
    half_win = win_size / 2.0
    half_orb = orb_size / 2.0
    if pos.endswith("right"):
        cx = screen_w - margin - half_orb
    else:
        cx = margin + half_orb
    if pos.startswith("bottom"):
        cy = screen_h - margin - half_orb - 44  # clear Windows taskbar
    else:
        cy = margin + half_orb
    return (cx - half_win, cy - half_win)


def _draw_glow_ring(surf, color, center, radius, thickness, layers=4):
    """Draw a circle ring with soft outward glow on an SRCALPHA surface."""
    if radius < 2:
        return
    for i in range(layers, 0, -1):
        alpha = int(52 / i)
        r = max(2, radius + i * 4)
        pygame.draw.circle(surf, (*color, alpha), center, r, thickness + i * 2)
    pygame.draw.circle(surf, (*color, 245), center, radius, thickness)


def _draw_glow_arc(surf, color, cx, cy, radius, start_a, end_a, thickness, layers=2):
    """Draw an orbital arc with soft glow on an SRCALPHA surface."""
    if radius < 4:
        return
    for i in range(layers, 0, -1):
        alpha = int(42 / i)
        r = max(4, radius + i * 3)
        rect = pygame.Rect(cx - r, cy - r, r * 2, r * 2)
        pygame.draw.arc(surf, (*color, alpha), rect, start_a, end_a, thickness + i * 2)
    rect = pygame.Rect(cx - radius, cy - radius, radius * 2, radius * 2)
    pygame.draw.arc(surf, (*color, 215), rect, start_a, end_a, thickness)


def _draw_epsilon_logo(surf, cx, cy, radius, color, alpha):
    """Draw a crisp geometric 'ε' centered dead-on (cx, cy) with zero font-metric drift at any orb size."""
    a = max(0, min(255, int(alpha)))
    if a <= 0 or radius < 6:
        return
    w_eps = radius * 0.39
    h_eps = radius * 0.48
    thick = max(3, int(round(radius * 0.13)))
    cap = max(1, thick // 2)
    rgba = (*color, a)
    # Upper and lower rounded bowls of the ε, mathematically symmetric around (cx, cy).
    for sign, a1, a2 in ((-1, math.radians(38), math.radians(270)), (1, math.radians(90), math.radians(322))):
        by = cy + sign * (h_eps * 0.44)
        rx, ry = w_eps * 0.94, h_eps * 0.52
        pts = []
        steps = 20
        for k in range(steps + 1):
            ang = a1 + (a2 - a1) * (k / steps)
            pts.append((cx + rx * math.cos(ang), by - ry * math.sin(ang)))
        pygame.draw.lines(surf, rgba, False, pts, thick)
        for px, py in pts:
            pygame.draw.circle(surf, rgba, (int(round(px)), int(round(py))), cap)
    # Center bar meeting both bowls cleanly
    x1 = int(round(cx - w_eps * 0.54))
    x2 = int(round(cx + w_eps * 0.48))
    pygame.draw.line(surf, rgba, (x1, int(round(cy))), (x2, int(round(cy))), thick)
    pygame.draw.circle(surf, rgba, (x2, int(round(cy))), cap)


class _LayeredBlitter:
    """Pushes a pygame RGBA surface to a Win32 WS_EX_LAYERED window with true per-pixel alpha (no dark halo)."""

    def __init__(self, hwnd: int, size: int):
        import ctypes
        from ctypes import wintypes as wt
        from PIL import Image

        self._ctypes = ctypes
        self._wt = wt
        self._Image = Image
        self.hwnd = hwnd
        self.size = size
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32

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

        self._BLENDFUNCTION = BLENDFUNCTION
        self.memdc = self.gdi32.CreateCompatibleDC(None)
        info = BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(info.bmiHeader)
        info.bmiHeader.biWidth = size
        info.bmiHeader.biHeight = -size  # top-down DIB
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        bits = ctypes.c_void_p()
        self.bitmap = self.gdi32.CreateDIBSection(
            self.memdc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0
        )
        if not self.bitmap or not bits.value:
            self.gdi32.DeleteDC(self.memdc)
            raise OSError("CreateDIBSection failed")
        self.bits = bits.value
        self.old = self.gdi32.SelectObject(self.memdc, self.bitmap)

    def present(self, surf: pygame.Surface, x: int, y: int) -> bool:
        raw = pygame.image.tobytes(surf, "RGBA")
        premult = self._Image.frombytes("RGBA", (self.size, self.size), raw).convert("RGBa").tobytes("raw", "BGRa")
        self._ctypes.memmove(self.bits, premult, len(premult))
        ct, wt = self._ctypes, self._wt
        blend = self._BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        ok = self.user32.UpdateLayeredWindow(
            self.hwnd, None, ct.byref(wt.POINT(int(x), int(y))),
            ct.byref(wt.SIZE(self.size, self.size)), self.memdc, ct.byref(wt.POINT(0, 0)),
            0, ct.byref(blend), 0x00000002,  # ULW_ALPHA
        )
        return bool(ok)

    def close(self):
        if getattr(self, "memdc", None):
            if getattr(self, "old", None):
                self.gdi32.SelectObject(self.memdc, self.old)
            if getattr(self, "bitmap", None):
                self.gdi32.DeleteObject(self.bitmap)
            self.gdi32.DeleteDC(self.memdc)
            self.memdc = None


def run_ui(tts_engine: KokoroTTSEngine, preview: bool = False, seconds: float = None,
           capture: str = None, orb_size: int = DEFAULT_ORB_SIZE, orb_corner: str = DEFAULT_CORNER):
    pygame.init()
    pygame.font.init()

    orb_px = max(14, min(80, int(orb_size or DEFAULT_ORB_SIZE)))
    corner = orb_corner if orb_corner in ORB_CORNERS else DEFAULT_CORNER
    # Window has generous transparent margin around the orb so glow & orbital arcs never clip.
    win_size = max(56, int(round(orb_px * 3.0)))
    hi_size = win_size * RENDER_SCALE

    screen = pygame.display.set_mode((win_size, win_size), pygame.NOFRAME)
    pygame.display.set_caption("Epsilon")

    layered = None
    try:
        import win32api
        import win32con
        import win32gui
        screen_w = win32api.GetSystemMetrics(0)
        screen_h = win32api.GetSystemMetrics(1)
        if os.environ.get("SDL_VIDEODRIVER") == "dummy":
            raise ImportError
        hwnd = pygame.display.get_wm_info()["window"]
        exstyle = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        win32gui.SetWindowLong(
            hwnd,
            win32con.GWL_EXSTYLE,
            exstyle | win32con.WS_EX_LAYERED | 0x00000080 | 0x08000000 | 0x00000020,
        )
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
        )
        try:
            layered = _LayeredBlitter(hwnd, win_size)
        except Exception:
            layered = None
            win32gui.SetLayeredWindowAttributes(hwnd, win32api.RGB(0, 0, 0), 0, win32con.LWA_COLORKEY)
    except ImportError:
        screen_w, screen_h = 1920, 1080
        hwnd = None

    clock = pygame.time.Clock()
    hi_cx = hi_cy = hi_size // 2
    hi_center = (hi_cx, hi_cy)
    # Main ring radius in supersampled pixels so full ring diameter matches orb_px cleanly.
    base_r = max(18.0, (orb_px * 0.44) * RENDER_SCALE)

    black = (0, 0, 0)
    home_x, home_y = corner_origin(screen_w, screen_h, win_size, orb_px, corner=corner)
    home_cx, home_cy = home_x + win_size / 2.0, home_y + win_size / 2.0
    cur_cx, cur_cy = float(home_cx), float(home_cy)
    cur_x, cur_y = float(home_x), float(home_y)
    hover = HoverMotion()
    bounds = (float(CORNER_MARGIN), float(CORNER_MARGIN), float(screen_w - CORNER_MARGIN), float(screen_h - 48))
    dodge_radius = orb_px / 2.0 + 6.0

    t = 0.0
    cur_color = list(STATE_COLORS.get(get_state(), STATE_COLORS["idle"]))
    cur_scale = 0.0 if get_state() == "sleep" else 1.0
    visibility = 0.0 if is_hidden else 1.0
    last_hide = None

    try:
        while True:
            dt = min(clock.tick(60) / 1000.0, 0.05)
            t += dt

            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    return
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                    return

            state = get_state()
            target_vis = 0.0 if is_hidden else 1.0
            visibility = _lerp(visibility, target_vis, 1.0 - math.exp(-8.0 * dt))

            target_scale = 0.0 if state == "sleep" else 1.0
            cur_scale = _lerp(cur_scale, target_scale, 1.0 - math.exp(-7.0 * dt))

            tgt_col = STATE_COLORS.get(state, STATE_COLORS["idle"])
            for ch in range(3):
                cur_color[ch] = _lerp(cur_color[ch], tgt_col[ch], 1.0 - math.exp(-5.0 * dt))
            col = tuple(max(1, min(255, round(c))) for c in cur_color)

            vol = tts_engine.current_volume if tts_engine else 0.0
            if preview and state == "speaking":
                vol = 1100 + 800 * math.sin(t * 5.0)

            scale = cur_scale * visibility
            if state == "idle":
                pulse = math.sin(t * 2.0) * (base_r * 0.06)
            elif state == "listening":
                pulse = math.sin(t * 5.2) * (base_r * 0.14) + math.sin(t * 11.0) * (base_r * 0.04)
            elif state == "thinking":
                pulse = math.sin(t * 7.5) * (base_r * 0.09)
            elif state == "speaking":
                audio_pulse = min(1.0, float(vol or 0.0) / 1200.0) * (base_r * 0.24)
                pulse = audio_pulse + math.sin(t * 3.8) * (base_r * 0.04)
            elif state == "booting":
                pulse = math.sin(t * 4.0) * (base_r * 0.10)
            else:
                pulse = 0.0

            r = int(round((base_r + pulse) * scale))

            # Dynamic cursor avoidance: glide smoothly out of the mouse's path and return home when clear
            target_c = (home_cx, home_cy)
            dodging = False
            if hwnd and state != "sleep" and not is_hidden:
                try:
                    import win32api as _wa_cur
                    cursor = _wa_cur.GetCursorPos()
                    target_c = hover.target((home_cx, home_cy), (cur_cx, cur_cy), cursor, dodge_radius, bounds, dt)
                    dodging = hover.destination is not None
                except Exception:
                    target_c = (home_cx, home_cy)
            cur_cx, cur_cy = glide((cur_cx, cur_cy), target_c, dt, fast=dodging)
            cur_x, cur_y = cur_cx - win_size / 2.0, cur_cy - win_size / 2.0
            moving = math.dist((cur_cx, cur_cy), target_c) > 3.0

            hi_surf = pygame.Surface((hi_size, hi_size), pygame.SRCALPHA)

            if r >= 4:
                # Dark obsidian backing disc so the ε stays crisp over any bright/light desktop wallpaper
                pygame.draw.circle(hi_surf, (12, 10, 9, int(205 * scale)), hi_center, max(2, int(r * 0.92)))

                # Subtle rotating orbital arcs (faster while thinking/speaking/dodging the cursor)
                speed = 3.2 if state == "thinking" else 2.0 if state == "speaking" else 0.9
                if moving:
                    speed *= 1.8
                arc_r = int(round(r * 1.36))
                arc_thick = max(2, int(round(r * 0.11)))
                _draw_glow_arc(hi_surf, col, hi_cx, hi_cy, arc_r, t * speed, t * speed + math.pi * 0.55, arc_thick, layers=2)
                _draw_glow_arc(hi_surf, col, hi_cx, hi_cy, arc_r, -t * speed * 1.3 + 2.2,
                               -t * speed * 1.3 + 2.2 + math.pi * 0.35, max(1, arc_thick - 1), layers=1)

                # Main glowing amber/gold ring
                ring_thick = max(4, int(round(r * (0.23 if state in ("listening", "speaking") else 0.18))))
                _draw_glow_ring(hi_surf, col, hi_center, r, ring_thick, layers=4)

                # Pixel-perfect centered geometric ε logo inside the orb
                logo_alpha = (235 if state == "idle" else 255) * scale
                _draw_epsilon_logo(hi_surf, hi_cx, hi_cy, r, col, logo_alpha)

            # Smooth-downsample 4x supersampled canvas onto the crisp corner window
            out_surf = pygame.transform.smoothscale(hi_surf, (win_size, win_size))

            presented_layered = False
            if hwnd:
                import win32api as _wa
                import win32con as _wc
                import win32gui as _wg
                should_hide = (is_hidden and visibility < 0.05) or (state == "sleep" and cur_scale < 0.03)
                if should_hide != last_hide:
                    last_hide = should_hide
                    _wg.ShowWindow(hwnd, _wc.SW_HIDE if should_hide else _wc.SW_SHOWNOACTIVATE)
                    if not should_hide:
                        _wg.SetWindowPos(
                            hwnd, _wc.HWND_TOPMOST, 0, 0, 0, 0,
                            _wc.SWP_NOMOVE | _wc.SWP_NOSIZE | _wc.SWP_NOACTIVATE,
                        )
                if not should_hide:
                    if layered is not None:
                        if layered.present(out_surf, int(round(cur_x)), int(round(cur_y))):
                            presented_layered = True
                        else:
                            layered.close()
                            layered = None
                            _wg.SetLayeredWindowAttributes(hwnd, _wa.RGB(0, 0, 0), 0, _wc.LWA_COLORKEY)
                    if not presented_layered:
                        _wg.SetWindowPos(
                            hwnd, _wc.HWND_TOPMOST,
                            int(round(cur_x)), int(round(cur_y)), 0, 0,
                            _wc.SWP_NOSIZE | _wc.SWP_NOACTIVATE,
                        )

            if not presented_layered:
                screen.fill(black)
                screen.blit(out_surf, (0, 0))
                pygame.display.flip()

            if seconds is not None and t >= seconds:
                if capture:
                    snapshot = pygame.Surface((win_size, win_size), pygame.SRCALPHA)
                    snapshot.blit(out_surf, (0, 0))
                    pygame.image.save(snapshot, capture)
                return
    finally:
        if layered is not None:
            layered.close()
        pygame.quit()
