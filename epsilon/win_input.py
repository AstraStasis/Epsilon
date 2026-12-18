"""Safe Windows input injection, low-level takeover/Esc-x2 hooks, and Background Mode execution.

Ported and adapted for Epsilon from the MIT-licensed Freefall Windows architecture:
- Every injected SendInput event carries `OUR_TAG` in `dwExtraInfo` so our listen-only
  `WH_KEYBOARD_LL` / `WH_MOUSE_LL` hook thread tells agent input apart from real human input.
- Pressing Escape twice within 1.0 s immediately stops the run and releases all held keys/buttons
  in EVERY mode (`background`, `drive`, `dry_run`, `guide`).
- In `drive` / `dry_run` modes, touching the keyboard or deliberately moving/clicking the mouse
  hands control straight back to the human (`takeover`) and releases held keys.
- In `background` mode, actions use UI Automation patterns (`Invoke`, `Toggle`, `SelectionItem`,
  `ExpandCollapse`, `Value.SetValue`) or `PostMessageW` bound to `(pid, creation_time)` so the
  human's cursor never moves and focus stays put.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import logging
import math
import threading
import time
from typing import Callable

log = logging.getLogger("epsilon")

# 32-bit magic tag ("EPSL") embedded in SendInput dwExtraInfo so our hooks ignore agent events.
OUR_TAG = 0x4550534C

# SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
WHEEL_DELTA = 120
LINES_PER_NOTCH = 3
TYPE_GAP_S = 0.015
MAX_TYPE_CHARS = 1000

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Low-level hooks & window messages
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_MOUSEHWHEEL = 0x020E

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t

KEY_ALIASES = {
    "ctrl": "control",
    "lctrl": "control",
    "rctrl": "rightcontrol",
    "alt": "option",
    "lalt": "option",
    "ralt": "rightoption",
    "win": "cmd",
    "super": "cmd",
    "meta": "cmd",
    "windows": "cmd",
    "enter": "return",
    "esc": "escape",
    "bksp": "delete",
    "backspace": "delete",
    "del": "forwarddelete",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "pgdown": "pagedown",
    "plus": "+",
    "minus": "-",
    "equal": "=",
    "equals": "=",
    "comma": ",",
    "period": ".",
    "slash": "/",
    "backslash": "\\",
}

MODIFIER_KEYS = frozenset({
    "control", "rightcontrol", "shift", "rightshift", "option", "rightoption", "cmd", "rightcmd",
})
CHORD_MODIFIERS = frozenset({
    "control", "rightcontrol", "option", "rightoption", "cmd", "rightcmd",
})
# Session-level chords (lock workstation, Ctrl+Alt+Del) that must NEVER be injected in any mode (Freefall #1105).
SESSION_DENY_COMBOS = (
    frozenset({"cmd", "l"}),
    frozenset({"control", "option", "forwarddelete"}),
)

VK_NAMES: dict[str, int] = {
    **{ch: ord(ch.upper()) for ch in "abcdefghijklmnopqrstuvwxyz"},
    **{ch: ord(ch) for ch in "0123456789"},
    "=": 0xBB, "+": 0xBB, "-": 0xBD, "[": 0xDB, "]": 0xDD, "'": 0xDE,
    ";": 0xBA, "\\": 0xDC, ",": 0xBC, "/": 0xBF, ".": 0xBE, "`": 0xC0,
    "return": 0x0D, "tab": 0x09, "space": 0x20, "delete": 0x08,
    "escape": 0x1B, "forwarddelete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "capslock": 0x14, "printscreen": 0x2C,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "volumeup": 0xAF, "volumedown": 0xAE, "mute": 0xAD,
    "cmd": 0x5B, "rightcmd": 0x5C,
    "shift": 0xA0, "rightshift": 0xA1,
    "control": 0xA2, "rightcontrol": 0xA3,
    "option": 0xA4, "rightoption": 0xA5,
}

EXTENDED_VKS = frozenset({
    0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28,
    0x90, 0x2C, 0x91, 0x5B, 0x5C, 0xA3, 0xA5,
})

BUTTON_DOWN = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}
BUTTON_UP = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}
BUTTON_WM = {
    "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
    "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
    "middle": (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
}

MOUSE_HOOK_KINDS = {
    WM_MOUSEMOVE: "mouse_move",
    WM_LBUTTONDOWN: "mouse_down",
    WM_RBUTTONDOWN: "mouse_down",
    WM_MBUTTONDOWN: "mouse_down",
    WM_XBUTTONDOWN: "mouse_down",
    WM_MOUSEWHEEL: "scroll",
    WM_MOUSEHWHEEL: "scroll",
}

_DPI_DONE = False


def ensure_dpi_aware() -> None:
    """Enables Per-Monitor v2 DPI awareness once so physical pixels match UIA and capture rects."""
    global _DPI_DONE
    if _DPI_DONE:
        return
    _DPI_DONE = True
    try:
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        else:
            user32.SetProcessDPIAware()
    except Exception:
        pass


def canonical_key(name: str) -> str:
    low = str(name or "").strip().lower()
    return KEY_ALIASES.get(low, low)


def parse_combo(combo: str | list[str] | tuple[str, ...]) -> list[str]:
    """Parses 'ctrl+shift+t' or ['ctrl', 't'] into canonical key names."""
    if isinstance(combo, (list, tuple)):
        parts = [str(p) for p in combo]
    else:
        raw = str(combo or "").strip()
        if raw == "+":
            return ["+"]
        parts = raw.replace("++", "+plus").split("+")
    keys = [canonical_key(p) for p in parts if str(p).strip()]
    for k in keys:
        if k not in VK_NAMES:
            raise ValueError(f"Unsupported Windows key: {k!r}")
    return keys


def normalize_absolute(x: float, y: float, left: int, top: int, width: int, height: int) -> tuple[int, int]:
    """Maps virtual-screen physical pixel (x, y) -> SendInput ABSOLUTE 0..65535."""
    def _axis(val: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((val - origin) * 65535 / (span - 1))
        return max(0, min(65535, int(scaled)))
    return _axis(x, left, width), _axis(y, top, height)


def chord_keys(keys: list[str] | tuple[str, ...] | set[str] | frozenset[str]) -> frozenset[str]:
    """Normalizes right-hand modifiers to left-hand and drops fn/globe for chord comparisons."""
    out = set()
    for raw in keys:
        k = canonical_key(raw)
        if k.startswith("right") and k != "right":
            k = k.removeprefix("right")
        if k not in ("fn", "globe") and k:
            out.add(k)
    return frozenset(out)


def is_session_deny_combo(keys: list[str] | tuple[str, ...] | set[str] | frozenset[str]) -> bool:
    """True when `keys` contains a session-disruptive system chord (Win+L, Ctrl+Alt+Del)."""
    norm = chord_keys(keys)
    return any(combo <= norm for combo in SESSION_DENY_COMBOS)


def type_refusal(n: int, limit: int = MAX_TYPE_CHARS) -> str | None:
    """Returns a clear refusal string when a `type` line exceeds `limit` characters (Freefall #1129/#1260)."""
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: Windows Drive types at most {limit} characters per line "
        f"(at 15 ms/char). Split the text into lines of at most {limit} characters each."
    )


def wheel_units(lines: int) -> int | None:
    """Converts scroll lines to Windows wheel units (40 units/line; 3 lines = 120 WHEEL_DELTA notch).

    Returns None if outside the signed 16-bit Windows wheel delta range [-32768, 32767] (Freefall #1195).
    """
    units = int(lines) * (WHEEL_DELTA // LINES_PER_NOTCH)
    if -32768 <= units <= 32767:
        return units
    return None


def scroll_delta_checked(value: int, *, units: str = "notches") -> int:
    """Converts `value` in 'notches' (120), 'lines' (40), or 'raw' (1) into a validated signed 16-bit wheel delta."""
    val = int(value)
    if units == "lines":
        scaled = wheel_units(val)
        if scaled is None:
            raise ValueError("scroll distance exceeds the Windows wheel range")
        return scaled
    if units == "raw":
        if not (-32768 <= val <= 32767):
            raise ValueError("scroll distance exceeds the Windows wheel range")
        return val
    # Default: "notches"
    scaled = val * WHEEL_DELTA
    if not (-32768 <= scaled <= 32767):
        raise ValueError("scroll distance exceeds the Windows wheel range")
    return scaled


def pace_delay_s(total_chars: int) -> float:
    """Per-character typing delay (flat 15 ms at every length — Win11 Notepad drops chars below 15 ms, Freefall #939)."""
    if total_chars <= 1:
        return 0.0
    return TYPE_GAP_S


class HeldLayout:
    """Pins the keyboard layout (HKL) that currently-held keys went down with so releases match even after focus shifts (#1561)."""

    def __init__(self) -> None:
        self._pinned = None

    def for_batch(self, front):
        return self._pinned if self._pinned is not None else front

    def after_batch(self, has_held: bool, used) -> None:
        self._pinned = used if has_held else None

    def for_release(self, front):
        used = self._pinned if self._pinned is not None else front
        self._pinned = None
        return used


def key_lparam(msg: int, scan: int, extended: bool) -> int:
    """Packs Win32 lParam for WM_KEYDOWN / WM_KEYUP."""
    val = 1 | ((scan & 0xFF) << 16)
    if extended:
        val |= 1 << 24
    if msg == WM_KEYUP:
        val |= (1 << 30) | (1 << 31)
    # Signed 32-bit representation for LPARAM
    if val >= 0x80000000:
        val -= 0x100000000
    return val


def point_lparam(x: int, y: int) -> int:
    """Packs signed (x, y) into Win32 LPARAM (low word = x, high word = y)."""
    val = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
    if val >= 0x80000000:
        val -= 0x100000000
    return val


# ---- Win32 ctypes structures ----

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


# ---- Process identity & UIPI elevation helpers ----

def process_creation_time(pid: int) -> int | None:
    """Returns process creation timestamp (64-bit FILETIME) to prevent PID-reuse races."""
    if not pid or pid <= 0:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not hproc:
            return None
        try:
            c_ft, e_ft, k_ft, u_ft = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            if not kernel32.GetProcessTimes(hproc, ctypes.byref(c_ft), ctypes.byref(e_ft),
                                            ctypes.byref(k_ft), ctypes.byref(u_ft)):
                return None
            # Check exit code: STILL_ACTIVE == 259
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(hproc, ctypes.byref(exit_code)) and exit_code.value != 259:
                return None
            return (c_ft.dwHighDateTime << 32) | c_ft.dwLowDateTime
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:
        return None


def _is_pid_elevated(pid: int) -> bool | None:
    """Returns True if `pid` runs elevated (Admin/UIPI), False if standard, None if indeterminate."""
    if not pid or pid <= 0:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not hproc:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) on another desktop process strongly indicates elevated/protected UIPI.
            return True if err == 5 else None
        try:
            htoken = wintypes.HANDLE()
            if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
                err = ctypes.get_last_error()
                return True if err == 5 else None
            try:
                elev = wintypes.DWORD(0)
                ret_len = wintypes.DWORD(0)
                ok = advapi32.GetTokenInformation(
                    htoken, TOKEN_ELEVATION, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
                )
                return bool(elev.value) if ok else None
            finally:
                kernel32.CloseHandle(htoken)
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:
        return None


def is_self_elevated() -> bool:
    import os
    return bool(_is_pid_elevated(os.getpid()))


def is_hwnd_uipi_blocked(hwnd: int) -> bool:
    """True when `hwnd` belongs to an elevated process while Epsilon is not elevated (SendInput/hooks blocked)."""
    if not hwnd:
        return False
    try:
        if is_self_elevated():
            return False
        user32 = ctypes.windll.user32
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        if not pid.value:
            return False
        return bool(_is_pid_elevated(int(pid.value)))
    except Exception:
        return False


def is_foreground_uipi_blocked() -> bool:
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return is_hwnd_uipi_blocked(int(hwnd)) if hwnd else False
    except Exception:
        return False


# ---- Held state & Tagged SendInput ----

@dataclass
class HeldState:
    """Tracks every keyboard key and mouse button currently held by the agent."""
    keys: set[str] = field(default_factory=set)
    buttons: set[str] = field(default_factory=set)

    def describe(self) -> str:
        items = sorted(self.keys) + [f"mouse:{b}" for b in sorted(self.buttons)]
        return ", ".join(items) if items else "none"

    def any_held(self) -> bool:
        return bool(self.keys or self.buttons)


class WindowsSendInput:
    """Tagged Win32 SendInput executor (Drive mode) with held-key tracking and guaranteed release_all()."""

    def __init__(self):
        ensure_dpi_aware()
        self.held = HeldState()
        self._held_layout = HeldLayout()
        self._lock = threading.Lock()
        self._user32 = None

    def _u32(self):
        if self._user32 is None:
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
            u32.SendInput.restype = wintypes.UINT
            self._user32 = u32
        return self._user32

    @staticmethod
    def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
        return inp

    @staticmethod
    def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
        return inp

    def _virtual_screen(self) -> tuple[int, int, int, int]:
        m = self._u32().GetSystemMetrics
        return (m(SM_XVIRTUALSCREEN), m(SM_YVIRTUALSCREEN), m(SM_CXVIRTUALSCREEN), m(SM_CYVIRTUALSCREEN))

    def _dispatch(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        arr = (INPUT * len(inputs))(*inputs)
        sent = self._u32().SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise PermissionError(
                f"SendInput sent {sent}/{len(inputs)} events (WinError {err}); target window may be elevated (UIPI)"
            )

    def _move_inputs(self, x: float, y: float) -> list[INPUT]:
        left, top, width, height = self._virtual_screen()
        nx, ny = normalize_absolute(x, y, left, top, width, height)
        return [self._mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)]

    def _front_layout(self):
        """Returns the foreground window's HKL keyboard layout handle, or None when unavailable."""
        try:
            u32 = self._u32()
            hwnd = u32.GetForegroundWindow()
            if not isinstance(hwnd, int) or hwnd <= 0:
                return None
            tid = u32.GetWindowThreadProcessId(wintypes.HWND(hwnd), None)
            if not isinstance(tid, int) or tid <= 0:
                return None
            hkl = u32.GetKeyboardLayout(tid)
            return hkl if isinstance(hkl, int) and hkl else None
        except Exception:
            return None

    def _vk_inputs(self, vk: int, *, up: bool, hkl=None) -> list[INPUT]:
        u32 = self._u32()
        scan_raw = None
        if hkl is not None and hasattr(u32, "MapVirtualKeyExW"):
            try:
                res = u32.MapVirtualKeyExW(vk, 0, hkl)
                if isinstance(res, int):
                    scan_raw = res
            except Exception:
                scan_raw = None
        if scan_raw is None:
            scan_raw = int(u32.MapVirtualKeyW(vk, 0))
        scan = int(scan_raw) & 0xFF
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return [self._key_input(vk=vk, scan=scan, flags=flags)]

    def user_holding_modifier(self) -> str | None:
        """Returns a modifier name if the human is physically holding one (excluding agent-held keys)."""
        u32 = self._u32()
        for name in MODIFIER_KEYS:
            if name in self.held.keys:
                continue
            vk = VK_NAMES[name]
            try:
                state = u32.GetAsyncKeyState(vk)
                if isinstance(state, int) and (state & 0x8000):
                    return name
            except Exception:
                continue
        return None

    def move(self, x: float, y: float) -> None:
        with self._lock:
            self._dispatch(self._move_inputs(x, y))

    def mouse_down(self, button: str = "left", x: float | None = None, y: float | None = None) -> None:
        btn = button.lower().strip()
        if btn not in BUTTON_DOWN:
            raise ValueError(f"Unknown mouse button: {button!r}")
        with self._lock:
            inputs = self._move_inputs(x, y) if (x is not None and y is not None) else []
            inputs.append(self._mouse_input(BUTTON_DOWN[btn]))
            self._dispatch(inputs)
            self.held.buttons.add(btn)

    def mouse_up(self, button: str = "left", x: float | None = None, y: float | None = None) -> None:
        btn = button.lower().strip()
        if btn not in BUTTON_UP:
            raise ValueError(f"Unknown mouse button: {button!r}")
        with self._lock:
            inputs = self._move_inputs(x, y) if (x is not None and y is not None) else []
            inputs.append(self._mouse_input(BUTTON_UP[btn]))
            self._dispatch(inputs)
            self.held.buttons.discard(btn)

    def click(self, x: float, y: float, *, button: str = "left", count: int = 1) -> None:
        btn = button.lower().strip()
        if btn not in BUTTON_DOWN:
            raise ValueError(f"Unknown mouse button: {button!r}")
        count = max(1, min(3, int(count)))
        with self._lock:
            self._dispatch(self._move_inputs(x, y))
        for idx in range(count):
            with self._lock:
                self._dispatch([self._mouse_input(BUTTON_DOWN[btn]), self._mouse_input(BUTTON_UP[btn])])
            if idx + 1 < count:
                time.sleep(0.055)

    def drag(self, x1: float, y1: float, x2: float, y2: float, *, button: str = "left",
             steps: int = 12, duration_s: float = 0.25, check_abort: Callable[[], bool] | None = None) -> None:
        self.mouse_down(button, x1, y1)
        try:
            steps = max(2, int(steps))
            dt = max(0.008, duration_s / steps)
            for i in range(1, steps + 1):
                if check_abort and check_abort():
                    return
                t = i / steps
                self.move(x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
                time.sleep(dt)
        finally:
            self.mouse_up(button, x2, y2)

    def scroll(self, dx: int = 0, dy: int = 0, x: float | None = None, y: float | None = None, *,
               units: str = "notches") -> None:
        """Scrolls in wheel notches, lines (40 units/line), or raw deltas (dy > 0 = down, matching Freefall grammar)."""
        up_delta = scroll_delta_checked(-int(dy), units=units) if dy else 0
        right_delta = scroll_delta_checked(int(dx), units=units) if dx else 0
        with self._lock:
            inputs = self._move_inputs(x, y) if (x is not None and y is not None) else []
            if up_delta:
                # Windows WHEEL positive = up, negative = down
                inputs.append(self._mouse_input(MOUSEEVENTF_WHEEL, data=up_delta))
            if right_delta:
                inputs.append(self._mouse_input(MOUSEEVENTF_HWHEEL, data=right_delta))
            self._dispatch(inputs)

    def hold_key(self, key: str) -> None:
        k = canonical_key(key)
        if k not in VK_NAMES:
            raise ValueError(f"Unsupported Windows key: {key!r}")
        if is_session_deny_combo(self.held.keys | {k}):
            raise PermissionError(f"Session lock/logout shortcut refused: {k!r}")
        with self._lock:
            layout = self._held_layout.for_batch(self._front_layout())
            self._dispatch(self._vk_inputs(VK_NAMES[k], up=False, hkl=layout))
            self.held.keys.add(k)
            self._held_layout.after_batch(bool(self.held.keys), layout)

    def release_key(self, key: str) -> None:
        k = canonical_key(key)
        if k not in VK_NAMES:
            raise ValueError(f"Unsupported Windows key: {key!r}")
        with self._lock:
            layout = self._held_layout.for_batch(self._front_layout())
            self._dispatch(self._vk_inputs(VK_NAMES[k], up=True, hkl=layout))
            self.held.keys.discard(k)
            self._held_layout.after_batch(bool(self.held.keys), layout)

    def press_keys(self, combo: str | list[str] | tuple[str, ...]) -> None:
        keys = parse_combo(combo)
        if not keys:
            return
        if is_session_deny_combo(set(keys) | self.held.keys):
            raise PermissionError(f"Session lock/logout shortcut refused: {combo!r}")
        with self._lock:
            layout = self._held_layout.for_batch(self._front_layout())
            down = []
            for k in keys:
                down.extend(self._vk_inputs(VK_NAMES[k], up=False, hkl=layout))
            up = []
            for k in reversed(keys):
                up.extend(self._vk_inputs(VK_NAMES[k], up=True, hkl=layout))
            try:
                self._dispatch(down)
                time.sleep(0.015)
            finally:
                try:
                    self._dispatch(up)
                except Exception:
                    pass

    def _foreground_hwnd(self) -> int | None:
        try:
            hwnd = self._u32().GetForegroundWindow()
            return int(hwnd) if isinstance(hwnd, int) and hwnd > 0 else None
        except Exception:
            return None

    def type_text(self, text: str, *, check_abort: Callable[[], bool] | None = None,
                  max_chars: int = MAX_TYPE_CHARS, check_modifiers: bool = True,
                  expected_hwnd: int | None = None) -> int:
        """Types Unicode text via paced 15 ms KEYEVENTF_UNICODE events.

        Refuses lines longer than `max_chars` (default 1,000) and stops immediately if `check_abort()` fires,
        a chord modifier is held (prevents accidental Ctrl/Win shortcuts), or foreground focus leaves `expected_hwnd`.
        """
        clean = str(text or "").replace("\r\n", "\n")
        if not clean:
            return 0
        why_long = type_refusal(len(clean), max_chars)
        if why_long:
            raise ValueError(why_long)
        if self.held.keys & CHORD_MODIFIERS:
            raise RuntimeError("typing refused while a chord modifier key is held")
        if check_modifiers and self.user_holding_modifier():
            return 0
        if expected_hwnd:
            fg = self._foreground_hwnd()
            if fg is not None and fg != int(expected_hwnd):
                return 0
        delay = pace_delay_s(len(clean))
        typed = 0
        for idx, ch in enumerate(clean):
            if idx > 0:
                if check_abort and check_abort():
                    break
                if check_modifiers and self.user_holding_modifier():
                    break
                if expected_hwnd:
                    fg = self._foreground_hwnd()
                    if fg is not None and fg != int(expected_hwnd):
                        break
            inputs: list[INPUT] = []
            if ch in ("\n", "\r"):
                inputs.extend(self._vk_inputs(VK_NAMES["return"], up=False))
                inputs.extend(self._vk_inputs(VK_NAMES["return"], up=True))
            elif ch == "\t":
                inputs.extend(self._vk_inputs(VK_NAMES["tab"], up=False))
                inputs.extend(self._vk_inputs(VK_NAMES["tab"], up=True))
            else:
                units = ch.encode("utf-16-le")
                for i in range(0, len(units), 2):
                    code_unit = units[i] | (units[i + 1] << 8)
                    inputs.append(self._key_input(scan=code_unit, flags=KEYEVENTF_UNICODE))
                    inputs.append(self._key_input(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            with self._lock:
                self._dispatch(inputs)
            typed += 1
            if delay > 0 and idx + 1 < len(clean):
                time.sleep(delay)
        return typed

    def release_all(self) -> list[str]:
        """Releases every key and mouse button currently held by the agent using its pinned keyboard layout. Never raises."""
        released: list[str] = []
        with self._lock:
            layout = self._held_layout.for_release(self._front_layout())
            for k in list(self.held.keys):
                try:
                    self._dispatch(self._vk_inputs(VK_NAMES[k], up=True, hkl=layout))
                    released.append(k)
                except Exception:
                    pass
                self.held.keys.discard(k)
            for btn in list(self.held.buttons):
                try:
                    self._dispatch([self._mouse_input(BUTTON_UP[btn])])
                    released.append(f"mouse:{btn}")
                except Exception:
                    pass
                self.held.buttons.discard(btn)
        return released


# ---- Low-level Esc-x2 & User Takeover Hook Monitor ----

class UserInputMonitor:
    """Listen-only WH_KEYBOARD_LL + WH_MOUSE_LL monitor (never swallows input).

    - Double Escape (within `esc_window_s` = 1.0 s) sets `stopped` in EVERY mode.
    - In `drive` / `dry_run` modes, real human keyboard/click/scroll or deliberate pointer
      movement (>= `move_threshold_px`) sets `taken_over`.
    - Events tagged with `OUR_TAG` are completely ignored.
    """

    def __init__(self, *, mode: str = "drive", on_stop: Callable[[str], None] | None = None,
                 on_takeover: Callable[[str], None] | None = None,
                 esc_window_s: float = 1.0, move_threshold_px: float = 28.0,
                 clock: Callable[[], float] = time.monotonic):
        self.mode = mode
        self.on_stop = on_stop
        self.on_takeover = on_takeover
        self.esc_window_s = float(esc_window_s)
        self.move_threshold_px = float(move_threshold_px)
        self.clock = clock

        self.stopped = threading.Event()
        self.taken_over = threading.Event()
        self.stop_reason: str = ""
        self.takeover_reason: str = ""
        self.error: str = ""

        self._last_esc_t: float | None = None
        self._anchor_pt: tuple[int, int] | None = None
        self._hook_thread_id: int | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    @property
    def interrupted(self) -> bool:
        return self.stopped.is_set() or self.taken_over.is_set()

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self._anchor_pt = None

    def reset(self) -> None:
        self.stopped.clear()
        self.taken_over.clear()
        self.stop_reason = ""
        self.takeover_reason = ""
        self._last_esc_t = None
        self._anchor_pt = None

    def handle_event(self, kind: str, *, vk: int | None = None, tagged: bool = False,
                     pt: tuple[int, int] | None = None, now: float | None = None) -> str | None:
        """Pure event state machine (headless-testable). Returns 'stop' | 'takeover' | None."""
        if tagged:
            return None
        t = self.clock() if now is None else now
        if kind == "key_down" and vk == VK_NAMES["escape"]:
            if self._last_esc_t is not None and (t - self._last_esc_t) <= self.esc_window_s:
                self._last_esc_t = None
                if not self.stopped.is_set():
                    self.stop_reason = "double_escape"
                    self.stopped.set()
                    if self.on_stop:
                        try:
                            self.on_stop("double_escape")
                        except Exception:
                            pass
                return "stop"
            self._last_esc_t = t
            # In drive/dry-run mode, even a single Escape cancels cleanly via takeover unless background/guide
            if self.mode in ("background", "guide"):
                return None

        # Background and Guide modes let the user keep working without interrupting the agent.
        if self.mode in ("background", "guide"):
            return None

        if kind == "mouse_move":
            if pt is None:
                return None
            if self._anchor_pt is None:
                self._anchor_pt = pt
                return None
            dist = math.hypot(pt[0] - self._anchor_pt[0], pt[1] - self._anchor_pt[1])
            if dist < self.move_threshold_px:
                return None
            reason = "user_mouse_move"
        elif kind in ("key_down", "mouse_down", "scroll"):
            reason = f"user_{kind}"
        else:
            return None

        if not self.taken_over.is_set():
            self.takeover_reason = reason
            self.taken_over.set()
            if self.on_takeover:
                try:
                    self.on_takeover(reason)
                except Exception:
                    pass
        return "takeover"

    def start(self, timeout: float = 1.0) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._ready.clear()
        self.error = ""
        self._thread = threading.Thread(target=self._run_hooks, daemon=True, name="epsilon-input-hooks")
        self._thread.start()
        self._ready.wait(timeout=timeout)
        return not self.error and self._hook_thread_id is not None

    def stop(self) -> None:
        tid = self._hook_thread_id
        if tid:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._hook_thread_id = None

    def __enter__(self) -> "UserInputMonitor":
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()

    def _run_hooks(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HANDLE

        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        def _kb_proc(n_code, wparam, lparam):
            if n_code >= 0 and int(wparam) in (WM_KEYDOWN, WM_SYSKEYDOWN):
                try:
                    info = KBDLLHOOKSTRUCT.from_address(int(lparam))
                    self.handle_event("key_down", vk=int(info.vkCode), tagged=(int(info.dwExtraInfo) == OUR_TAG))
                except Exception:
                    pass
            return user32.CallNextHookEx(None, n_code, wparam, lparam)

        def _ms_proc(n_code, wparam, lparam):
            if n_code >= 0:
                kind = MOUSE_HOOK_KINDS.get(int(wparam))
                if kind is not None:
                    try:
                        info = MSLLHOOKSTRUCT.from_address(int(lparam))
                        self.handle_event(kind, tagged=(int(info.dwExtraInfo) == OUR_TAG),
                                          pt=(int(info.pt.x), int(info.pt.y)))
                    except Exception:
                        pass
            return user32.CallNextHookEx(None, n_code, wparam, lparam)

        kb_ref = HOOKPROC(_kb_proc)
        ms_ref = HOOKPROC(_ms_proc)
        hmod = kernel32.GetModuleHandleW(None)
        h_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kb_ref, hmod, 0)
        if not h_kb:
            self.error = f"keyboard hook failed (WinError {ctypes.get_last_error()})"
            self._ready.set()
            return
        h_ms = user32.SetWindowsHookExW(WH_MOUSE_LL, ms_ref, hmod, 0)
        if not h_ms:
            err = ctypes.get_last_error()
            user32.UnhookWindowsHookEx(h_kb)
            self.error = f"mouse hook failed (WinError {err})"
            self._ready.set()
            return

        self._hook_thread_id = int(kernel32.GetCurrentThreadId())
        self._ready.set()
        try:
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    if ret == -1:
                        self.error = f"hook pump failed (WinError {ctypes.get_last_error()})"
                        self.stop_reason = "hook_error"
                        self.stopped.set()
                    break
        finally:
            user32.UnhookWindowsHookEx(h_kb)
            user32.UnhookWindowsHookEx(h_ms)
            self._hook_thread_id = None


# ---- Background Mode: UIA Patterns + PostMessageW ----

@dataclass(frozen=True)
class TargetBinding:
    """Identifies a live Windows process instance safely (PID + creation time prevents PID reuse)."""
    hwnd: int
    pid: int
    start_time: int


def bind_window(hwnd: int) -> TargetBinding | None:
    if not hwnd:
        return None
    try:
        user32 = ctypes.windll.user32
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        if not pid.value:
            return None
        st = process_creation_time(int(pid.value))
        if st is None:
            return None
        return TargetBinding(hwnd=int(hwnd), pid=int(pid.value), start_time=st)
    except Exception:
        return None


def _hwnd_belongs_to(hwnd: int, target: TargetBinding) -> bool:
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        return int(pid.value) == target.pid and process_creation_time(target.pid) == target.start_time
    except Exception:
        return False


def uia_invoke_element(live_element, action: str = "press", text: str = "", *, background: bool = True) -> tuple[bool, str]:
    """Acts on a cached/live UIA element via native UIA patterns without moving the cursor.

    Supports both `comtypes` raw `IUIAutomationElement` and `uiautomation.Control` wrappers.
    Strictly refuses password fields (`IsPassword == True`).
    Returns `(ok, detail_or_reason)`.
    """
    if live_element is None:
        return False, "stale_target"

    # 1. Password guard: never read or act on password fields by element!
    try:
        if hasattr(live_element, "CurrentIsPassword"):
            if bool(live_element.CurrentIsPassword):
                return False, "password_field_refused"
        elif getattr(live_element, "IsPassword", False):
            return False, "password_field_refused"
    except Exception:
        return False, "password_check_failed"

    # Helper for comtypes raw IUIAutomationElement vs uiautomation wrapper
    is_comtypes = hasattr(live_element, "GetCurrentPatternAs")

    if action == "focus":
        if background:
            return False, "needs_drive_mode: focus steals foreground"
        try:
            live_element.SetFocus()
            return True, "uia_focus"
        except Exception as exc:
            return False, f"focus_failed: {exc}"

    if action == "type":
        try:
            if is_comtypes:
                import comtypes.client
                uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
                vp = live_element.GetCurrentPatternAs(uia_mod.UIA_ValuePatternId, uia_mod.IUIAutomationValuePattern)
                if vp:
                    if bool(vp.CurrentIsReadOnly):
                        return False, "read_only_field"
                    vp.SetValue(str(text))
                    return True, "uia_value_set"
            else:
                vp = live_element.GetValuePattern() if hasattr(live_element, "GetValuePattern") else None
                if vp is not None:
                    if getattr(vp, "IsReadOnly", False):
                        return False, "read_only_field"
                    vp.SetValue(str(text))
                    return True, "uia_value_set"
        except Exception as exc:
            return False, f"needs_drive_mode: value_pattern_unavailable ({exc})"
        return False, "needs_drive_mode: no_value_pattern"

    # action == "press"
    if is_comtypes:
        try:
            import comtypes.client
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            for pid, iface, method_name, label in (
                (uia_mod.UIA_InvokePatternId, uia_mod.IUIAutomationInvokePattern, "Invoke", "uia_invoke"),
                (uia_mod.UIA_TogglePatternId, uia_mod.IUIAutomationTogglePattern, "Toggle", "uia_toggle"),
                (uia_mod.UIA_SelectionItemPatternId, uia_mod.IUIAutomationSelectionItemPattern, "Select", "uia_select"),
                (uia_mod.UIA_ExpandCollapsePatternId, uia_mod.IUIAutomationExpandCollapsePattern, "Expand", "uia_expand"),
                (uia_mod.UIA_LegacyIAccessiblePatternId, uia_mod.IUIAutomationLegacyIAccessiblePattern, "DoDefaultAction", "uia_default_action"),
            ):
                try:
                    pat = live_element.GetCurrentPatternAs(pid, iface)
                    if pat:
                        getattr(pat, method_name)()
                        return True, label
                except Exception:
                    continue
        except Exception as exc:
            return False, f"needs_drive_mode: {exc}"
        return False, "needs_drive_mode: no_press_pattern"

    # uiautomation wrapper fallback
    for getter, method_name, label in (
        ("GetInvokePattern", "Invoke", "uia_invoke"),
        ("GetTogglePattern", "Toggle", "uia_toggle"),
        ("GetSelectionItemPattern", "Select", "uia_select"),
        ("GetExpandCollapsePattern", "Expand", "uia_expand"),
        ("GetLegacyIAccessiblePattern", "DoDefaultAction", "uia_default_action"),
    ):
        try:
            fn = getattr(live_element, getter, None)
            pat = fn() if callable(fn) else None
            if pat is not None:
                getattr(pat, method_name)()
                return True, label
        except Exception:
            continue
    return False, "needs_drive_mode: no_press_pattern"


def background_post_click(target: TargetBinding, x: int, y: int, button: str = "left") -> tuple[bool, str]:
    """Posts WM_*BUTTONDOWN/UP to the child window of `target` at screen (x, y) without moving the pointer."""
    btn = button.lower().strip()
    if btn not in BUTTON_WM:
        return False, f"unknown_button: {button}"
    try:
        user32 = ctypes.windll.user32
        pt = wintypes.POINT(int(x), int(y))
        child = int(user32.WindowFromPoint(pt))
        if not child or not _hwnd_belongs_to(child, target):
            return False, "needs_drive_mode: off_target_window"
        client_pt = wintypes.POINT(int(x), int(y))
        user32.ScreenToClient(wintypes.HWND(child), ctypes.byref(client_pt))
        lp = point_lparam(client_pt.x, client_pt.y)
        down_msg, up_msg, mk = BUTTON_WM[btn]
        if not user32.PostMessageW(wintypes.HWND(child), down_msg, mk, lp):
            return False, "post_failed"
        time.sleep(0.015)
        if not user32.PostMessageW(wintypes.HWND(child), up_msg, 0, lp):
            return False, "post_failed"
        return True, "bg_post_click"
    except Exception as exc:
        return False, f"bg_post_error: {exc}"


def background_post_wheel(target: TargetBinding, x: int, y: int, *, dx: int = 0, dy: int = 0,
                          units: str = "notches") -> tuple[bool, str]:
    """Posts WM_MOUSEWHEEL / WM_MOUSEHWHEEL to `target` at screen (x, y) without moving the pointer."""
    try:
        up_delta = scroll_delta_checked(-int(dy), units=units) if dy else 0
        right_delta = scroll_delta_checked(int(dx), units=units) if dx else 0
    except ValueError:
        return False, "scroll_out_of_range"
    try:
        user32 = ctypes.windll.user32
        pt = wintypes.POINT(int(x), int(y))
        child = int(user32.WindowFromPoint(pt))
        if not child or not _hwnd_belongs_to(child, target):
            return False, "needs_drive_mode: off_target_window"
        lp = point_lparam(int(x), int(y))
        if up_delta:
            user32.PostMessageW(wintypes.HWND(child), WM_MOUSEWHEEL, (up_delta & 0xFFFF) << 16, lp)
        if right_delta:
            user32.PostMessageW(wintypes.HWND(child), WM_MOUSEHWHEEL, (right_delta & 0xFFFF) << 16, lp)
        return True, "bg_post_wheel"
    except Exception as exc:
        return False, f"bg_post_error: {exc}"


def background_post_keys(target: TargetBinding, combo: str | list[str]) -> tuple[bool, str]:
    """Posts a non-modifier key press to `target` without stealing focus. Refuses modifier shortcuts."""
    try:
        keys = parse_combo(combo)
    except ValueError as exc:
        return False, str(exc)
    if any(k in MODIFIER_KEYS for k in keys) or len(keys) > 1:
        return False, "needs_drive_mode: modifier shortcuts require drive mode on Windows"
    if not keys:
        return False, "empty_key"
    if not _hwnd_belongs_to(target.hwnd, target):
        return False, "needs_drive_mode: target_exited"
    try:
        user32 = ctypes.windll.user32
        vk = VK_NAMES[keys[0]]
        scan = int(user32.MapVirtualKeyW(vk, 0)) & 0xFF
        ext = vk in EXTENDED_VKS
        user32.PostMessageW(wintypes.HWND(target.hwnd), WM_KEYDOWN, vk, key_lparam(WM_KEYDOWN, scan, ext))
        time.sleep(0.01)
        user32.PostMessageW(wintypes.HWND(target.hwnd), WM_KEYUP, vk, key_lparam(WM_KEYUP, scan, ext))
        return True, "bg_post_key"
    except Exception as exc:
        return False, f"bg_post_error: {exc}"


def background_post_text(target: TargetBinding, text: str) -> tuple[bool, str]:
    """Posts WM_CHAR messages to `target` without stealing focus."""
    if not _hwnd_belongs_to(target.hwnd, target):
        return False, "needs_drive_mode: target_exited"
    try:
        user32 = ctypes.windll.user32
        hwnd = wintypes.HWND(target.hwnd)
        for ch in str(text or "").replace("\r\n", "\n"):
            if ch in ("\n", "\r"):
                vk = VK_NAMES["return"]
                scan = int(user32.MapVirtualKeyW(vk, 0)) & 0xFF
                user32.PostMessageW(hwnd, WM_KEYDOWN, vk, key_lparam(WM_KEYDOWN, scan, False))
                user32.PostMessageW(hwnd, WM_KEYUP, vk, key_lparam(WM_KEYUP, scan, False))
            elif ch == "\t":
                vk = VK_NAMES["tab"]
                scan = int(user32.MapVirtualKeyW(vk, 0)) & 0xFF
                user32.PostMessageW(hwnd, WM_KEYDOWN, vk, key_lparam(WM_KEYDOWN, scan, False))
                user32.PostMessageW(hwnd, WM_KEYUP, vk, key_lparam(WM_KEYUP, scan, False))
            else:
                units = ch.encode("utf-16-le")
                for i in range(0, len(units), 2):
                    unit = units[i] | (units[i + 1] << 8)
                    user32.PostMessageW(hwnd, WM_CHAR, unit, 1)
        return True, "bg_post_text"
    except Exception as exc:
        return False, f"bg_post_error: {exc}"
