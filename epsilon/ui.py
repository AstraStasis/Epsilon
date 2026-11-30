from __future__ import annotations
import os, math, random
import pygame
KokoroTTSEngine = object  # Legacy annotation; rendering accepts the lightweight volume proxy.
current_state = "sleep"
is_hidden = False
_SLEEP_FLAG = True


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
    """Latched hover destinations with frame-rate independent easing."""

    def __init__(self):
        self.destination = None
        self.clear_time = 0.0
        self.cooldown = 0.0

    def target(self, home, current, cursor, radius, bounds, dt):
        self.cooldown = max(0.0, self.cooldown - dt)
        near_home = math.dist(home, cursor) < radius + 65
        near_current = math.dist(current, cursor) < radius + 18
        if self.destination is not None:
            self.clear_time = 0.0 if (near_home or near_current) else self.clear_time + dt
            if self.clear_time > 2.0:
                self.destination = None
                self.cooldown = 1.0
        if near_current and self.cooldown == 0.0:
            left, top, right, bottom = bounds
            candidates = [(home[0], home[1] + dy) for dy in (-240, 240)]
            candidates.append((home[0] - 240, home[1]))
            candidates = [
                (
                    max(left + radius, min(right - radius, x)),
                    max(top + radius, min(bottom - radius, y)),
                )
                for x, y in candidates
            ]
            self.destination = max(candidates, key=lambda p: math.dist(p, cursor))
            self.clear_time = 0.0
            self.cooldown = 1.2
        return self.destination or home


def glide(current, target, dt):
    distance = math.dist(current, target)
    fraction = min(1.0 - math.exp(-4.0 * dt), 650.0 * dt / max(distance, 1e-9))
    return tuple(a + (b - a) * fraction for a, b in zip(current, target))


def _lerp(a, b, t):
    return a + (b - a) * t


def _draw_glow_ring(surf, color, center, radius, thickness, layers=4):
    """Draw a circle ring with soft outward glow on an SRCALPHA surface."""
    if radius < 2:
        return
    for i in range(layers, 0, -1):
        alpha = int(55 / i)
        r = max(2, radius + i * 5)
        pygame.draw.circle(surf, (*color, alpha), center, r, thickness + i * 2)
    pygame.draw.circle(surf, (*color, 240), center, radius, thickness)


def _draw_glow_arc(surf, color, cx, cy, radius, start_a, end_a, thickness, layers=3):
    """Draw an arc with soft glow on an SRCALPHA surface."""
    if radius < 4:
        return
    for i in range(layers, 0, -1):
        alpha = int(50 / i)
        r = max(4, radius + i * 4)
        rect = pygame.Rect(cx - r, cy - r, r * 2, r * 2)
        pygame.draw.arc(surf, (*color, alpha), rect, start_a, end_a, thickness + i * 2)
    rect = pygame.Rect(cx - radius, cy - radius, radius * 2, radius * 2)
    pygame.draw.arc(surf, (*color, 230), rect, start_a, end_a, thickness)


def run_ui(tts_engine: KokoroTTSEngine, preview: bool = False, seconds: float = None, capture: str = None):
    pygame.init()
    pygame.font.init()

    WIDTH, HEIGHT = 440, 440
    screen = pygame.display.set_mode((WIDTH, HEIGHT), pygame.NOFRAME)
    pygame.display.set_caption("Epsilon")

    try:
        import win32api, win32con, win32gui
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
        win32gui.SetLayeredWindowAttributes(hwnd, win32api.RGB(0, 0, 0), 0, win32con.LWA_COLORKEY)
    except ImportError:
        screen_w, screen_h = 1920, 1080
        hwnd = None

    clock = pygame.time.Clock()
    font_label = pygame.font.SysFont("Consolas", 12, bold=True)
    font_symbol = pygame.font.SysFont("Segoe UI", 64)
    font_tiny = pygame.font.SysFont("Consolas", 9)
    motion = HoverMotion()

    BLACK = (0, 0, 0)
    CX, CY = WIDTH // 2, HEIGHT // 2
    CENTER = (CX, CY)
    BASE_R = 108

    STATE_COLORS = {
        "idle": (235, 175, 48),
        "listening": (255, 207, 93),
        "thinking": (196, 91, 24),
        "speaking": (255, 232, 173),
        "booting": (235, 175, 48),
        "sleep": (64, 40, 17),
    }
    STATE_LABELS = {
        "idle": "STANDBY",
        "listening": "LISTENING",
        "thinking": "PROCESSING",
        "speaking": "RESPONDING",
        "booting": "INITIALIZING",
        "sleep": "SLEEP",
    }

    t = 0.0
    boot_start_t = None
    cur_color = list(STATE_COLORS["sleep"])
    cur_radius = 0.0
    visibility = 1.0
    current_scale = 0.0 if get_state() == "sleep" else 1.0
    cur_x = float(screen_w // 2 - WIDTH // 2)
    cur_y = float(screen_h // 2 - HEIGHT // 2)
    last_hide = False
    particles = []

    while True:
        dt = clock.tick(60) / 1000.0
        dt = min(dt, 0.05)
        t += dt

        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                pygame.quit()
                return
            elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                pygame.quit()
                return

        state = get_state()
        target_vis = 0.0 if is_hidden else 1.0
        visibility = _lerp(visibility, target_vis, 0.08)

        tgt_col = STATE_COLORS.get(state, STATE_COLORS["idle"])
        for channel in range(3):
            cur_color[channel] = _lerp(cur_color[channel], tgt_col[channel], 1.0 - math.exp(-3.0 * dt))
        col = tuple(round(c) for c in cur_color)

        vol = tts_engine.current_volume if tts_engine else 0.0
        if preview and state == "speaking":
            vol = 1100 + 800 * math.sin(t * 5.0)

        if state == "booting":
            if boot_start_t is None:
                boot_start_t = t
            progress = min(1.0, (t - boot_start_t) / 2.0)
            pulse = (BASE_R * progress) - BASE_R
            cur_radius = (BASE_R + pulse) * visibility
        else:
            boot_start_t = None
            if state == "idle":
                pulse = math.sin(t * 1.8) * 6
            elif state == "sleep":
                pulse = math.sin(t * 1.5) * 4
            elif state == "listening":
                pulse = math.sin(t * 4.5) * 18 + math.sin(t * 11.3) * 5
            elif state == "thinking":
                pulse = math.sin(t * 7.5) * 12 + math.sin(t * 3.2) * 4
            elif state == "speaking":
                audio_pulse = (vol / 1000.0) * 12.0
                pulse = min(60.0, audio_pulse + math.sin(t * 3.5) * 4.0)
            else:
                pulse = 0.0

            target_r = (BASE_R + pulse) * visibility
            lerp_k = 0.4 if state == "speaking" else 0.22
            cur_radius = _lerp(cur_radius, target_r, lerp_k)

        r = max(1, int(cur_radius))

        if state in ("listening", "thinking", "speaking") and visibility > 0.5:
            spawn_rate = 2 if (state == "speaking" and vol > 1000) else (1 if random.random() < 0.3 else 0)
            for _ in range(spawn_rate):
                particles.append({
                    "angle": random.uniform(0, math.pi * 2),
                    "dist": r + random.uniform(5, 15),
                    "speed": random.uniform(20, 60),
                    "size": random.uniform(1, 3.5),
                    "alpha": 255,
                })

        for p in particles:
            p["dist"] += p["speed"] * dt
            p["angle"] += dt * 0.5
            p["alpha"] -= 180 * dt
        particles = [p for p in particles if p["alpha"] > 0]

        screen.fill(BLACK)
        surf = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)

        for p in particles:
            px = CX + p["dist"] * math.cos(p["angle"])
            py = CY + p["dist"] * math.sin(p["angle"])
            pygame.draw.circle(surf, (*col, int(max(0, p["alpha"]))), (int(px), int(py)), int(p["size"]))

        OUTER_R = r + 48
        if OUTER_R > 10:
            pygame.draw.circle(surf, (*col, 35), CENTER, OUTER_R, 1)
            num_ticks = 36
            for i in range(num_ticks):
                angle = (2 * math.pi * i / num_ticks) - math.pi / 2
                major = i % 9 == 0
                tlen = 9 if major else (5 if i % 3 == 0 else 3)
                talpha = 200 if major else (100 if i % 3 == 0 else 50)
                ox = CX + OUTER_R * math.cos(angle)
                oy = CY + OUTER_R * math.sin(angle)
                ix = CX + (OUTER_R - tlen) * math.cos(angle)
                iy = CY + (OUTER_R - tlen) * math.sin(angle)
                pygame.draw.line(surf, (*col, talpha), (int(ix), int(iy)), (int(ox), int(oy)), 2 if major else 1)

        segs = [
            (r + 24, t * 0.9, math.pi / 3.5, 2),
            (r + 24, -t * 1.3 + 2.1, math.pi / 4.5, 2),
            (r + 14, t * 2.1 + 1.0, math.pi / 6, 1),
        ]
        for seg_r, seg_t, seg_span, seg_thick in segs:
            if seg_r > 4:
                _draw_glow_arc(surf, col, CX, CY, seg_r, seg_t, seg_t + seg_span, seg_thick, layers=2)

        INNER_STATIC = max(2, int(r * 0.58))
        pygame.draw.circle(surf, (*col, 55), CENTER, INNER_STATIC, 1)

        ring_thick = 5 if state in ("listening", "speaking") else 3
        _draw_glow_ring(surf, col, CENTER, r, ring_thick, layers=5)

        clen = max(8, int(r * 0.28))
        for dx, dy in [(1, 0), (-1, 0), (0, 1), (0, -1)]:
            x0, y0 = CX + dx * 6, CY + dy * 6
            x1, y1 = CX + dx * (6 + clen), CY + dy * (6 + clen)
            pygame.draw.line(surf, (*col, 35), (x0, y0), (x1, y1), 1)

        br = OUTER_R + 8
        bthick = 1
        brackets = [
            (-math.pi * 3 / 4, -math.pi / 2),
            (-math.pi / 4, 0),
            (math.pi / 4, math.pi / 2),
            (math.pi * 3 / 4, math.pi),
        ]
        for sa, ea in brackets:
            if br > 4:
                brect = pygame.Rect(CX - br, CY - br, br * 2, br * 2)
                pygame.draw.arc(surf, (*col, 120), brect, sa, ea, bthick + 1)

        core_r = max(1, min(35, int(r * 0.36)))
        pygame.draw.circle(surf, (16, 13, 10, int(230 * visibility)), CENTER, core_r)
        symbol = font_symbol.render("ε", True, col)
        symbol.set_alpha(int(230 * visibility))
        if r < 70:
            size = max(1, int(symbol.get_height() * r / 70))
            symbol = pygame.transform.smoothscale(
                symbol, (max(1, int(symbol.get_width() * r / 70)), size)
            )
        surf.blit(symbol, symbol.get_rect(center=(CX, CY - 3)))

        label_text = STATE_LABELS.get(state, state.upper())
        label_surf = font_label.render(label_text, True, col)
        label_surf.set_alpha(int(180 * visibility))
        surf.blit(label_surf, (CX - label_surf.get_width() // 2, CY + r + 32))

        title_surf = font_tiny.render("EPSILON", True, col)
        title_surf.set_alpha(int(90 * visibility))
        surf.blit(title_surf, (CX - title_surf.get_width() // 2, CY - r - 24))

        if state == "booting":
            target_scale = 1.0
            tx = screen_w / 2 - WIDTH / 2
            ty = screen_h / 2 - HEIGHT / 2
        elif state == "sleep":
            target_scale = 0.0
            tx, ty = cur_x, cur_y
        else:
            target_scale = 0.55
            padding_right = (WIDTH * (1 - target_scale)) / 2
            tx = screen_w - WIDTH + padding_right - 40
            ty = screen_h / 2 - HEIGHT / 2

        current_scale = _lerp(current_scale, target_scale, 0.06)

        if current_scale < 0.99:
            scaled_w = int(WIDTH * current_scale)
            scaled_h = int(HEIGHT * current_scale)
            if scaled_w > 1 and scaled_h > 1:
                scaled_surf = pygame.transform.smoothscale(surf, (scaled_w, scaled_h))
                screen.blit(scaled_surf, (WIDTH // 2 - scaled_w // 2, HEIGHT // 2 - scaled_h // 2))
        else:
            screen.blit(surf, (0, 0))

        if hwnd and state not in ("booting", "sleep") and not is_hidden:
            import win32api
            center_target = motion.target(
                (tx + CX, ty + CY),
                (cur_x + CX, cur_y + CY),
                win32api.GetCursorPos(),
                120,
                (0, 0, screen_w, screen_h),
                dt,
            )
            tx, ty = center_target[0] - CX, center_target[1] - CY
        cur_x, cur_y = glide((cur_x, cur_y), (tx, ty), dt)

        if hwnd:
            import win32con as _wc, win32gui as _wg
            should_hide = (is_hidden and visibility < 0.05) or (state == "sleep" and current_scale < 0.02)
            if should_hide != last_hide:
                last_hide = should_hide
                _wg.ShowWindow(hwnd, _wc.SW_HIDE if should_hide else _wc.SW_SHOWNOACTIVATE)
            if not should_hide:
                _wg.SetWindowPos(
                    hwnd,
                    _wc.HWND_TOPMOST,
                    int(cur_x),
                    int(cur_y),
                    0,
                    0,
                    _wc.SWP_NOSIZE | _wc.SWP_NOACTIVATE,
                )

        pygame.display.flip()
        if seconds is not None and t >= seconds:
            if capture:
                snapshot = pygame.Surface((WIDTH, HEIGHT))
                snapshot.fill(BLACK)
                snapshot.blit(surf, (0, 0))
                pygame.image.save(snapshot, capture)
            pygame.quit()
            return


