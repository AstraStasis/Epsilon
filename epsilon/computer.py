"""Extended Windows computer-control tools.

Every public function here is registered into desktop.AVAILABLE_TOOLS, so both the
deterministic router and the multi-step LLM planner can use it. The first docstring
line is shown to the planner, so keep it short and precise.
"""
from __future__ import annotations
import ast
import ctypes
import operator
import os
import re
import socket
import subprocess
import time
import webbrowser
from urllib.parse import quote_plus

try:
    import pyautogui
except ImportError:  # pragma: no cover
    pyautogui = None
try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

HOME = os.path.expanduser("~")
USER_DIRS = {name.lower(): os.path.join(HOME, name) for name in
             ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")}

# Tools that need a spoken "confirm" before running (handled by Brain).
CONFIRM_TOOLS = {
    "empty_recycle_bin": "Emptying the recycle bin permanently deletes its contents.",
    "shutdown_computer": "This will shut down the computer.",
    "restart_computer": "This will restart the computer.",
    "sign_out": "This will sign you out of Windows.",
    "sleep_computer": "This will put the computer to sleep.",
    "delete_file": "This will move the file to the recycle bin.",
    "force_quit_app": "Force quitting can lose unsaved work.",
}


def _hotkey(*keys, focus=False):
    if focus:
        from . import desktop
        hwnd = desktop._get_target_app_window()
        if hwnd:
            desktop._force_foreground_window(hwnd)
    pyautogui.hotkey(*keys)
    time.sleep(0.05)


def _run(args, timeout=10):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=flags)


# ---------------------------------------------------------------- default apps

def _app_path(exe: str) -> str | None:
    """Resolves an installed executable through the Windows App Paths registry."""
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as key:
                value = winreg.QueryValue(key, None)
                if value and os.path.exists(value.strip('"')):
                    return value.strip('"')
        except OSError:
            continue
    return None


def word_installed() -> bool:
    return _app_path("winword.exe") is not None


def default_document_app() -> str:
    """'word' when Microsoft Word is installed, otherwise 'notepad'."""
    return "word" if word_installed() else "notepad"


def launch_blank_word_document() -> bool:
    path = _app_path("winword.exe")
    if not path:
        return False
    # /w opens straight into a blank document instead of the start screen.
    subprocess.Popen([path, "/w"])
    return True


# ---------------------------------------------------------------- power & session

def shutdown_computer() -> str:
    """Shuts down the PC in 15 seconds (say cancel shutdown to abort)."""
    _run(["shutdown", "/s", "/t", "15"])
    return "Shutting down in 15 seconds. Say cancel shutdown to stop it."


def restart_computer() -> str:
    """Restarts the PC in 15 seconds (say cancel shutdown to abort)."""
    _run(["shutdown", "/r", "/t", "15"])
    return "Restarting in 15 seconds. Say cancel shutdown to stop it."


def cancel_shutdown() -> str:
    """Cancels a pending shutdown or restart."""
    result = _run(["shutdown", "/a"])
    return "Cancelled the pending shutdown." if result.returncode == 0 else "There was no pending shutdown."


def sign_out() -> str:
    """Signs the current user out of Windows."""
    _run(["shutdown", "/l"])
    return "Signing out."


def sleep_computer() -> str:
    """Puts the PC to sleep."""
    subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
    return "Going to sleep."


# ---------------------------------------------------------------- display & settings

SETTINGS_PAGES = {
    "wifi": "ms-settings:network-wifi", "wi-fi": "ms-settings:network-wifi",
    "network": "ms-settings:network", "internet": "ms-settings:network",
    "bluetooth": "ms-settings:bluetooth", "devices": "ms-settings:bluetooth",
    "display": "ms-settings:display", "screen": "ms-settings:display", "brightness": "ms-settings:display",
    "night light": "ms-settings:nightlight", "sound": "ms-settings:sound", "audio": "ms-settings:sound",
    "notifications": "ms-settings:notifications", "power": "ms-settings:powersleep",
    "battery": "ms-settings:batterysaver", "storage": "ms-settings:storagesense",
    "apps": "ms-settings:appsfeatures", "default apps": "ms-settings:defaultapps",
    "startup apps": "ms-settings:startupapps", "personalization": "ms-settings:personalization",
    "background": "ms-settings:personalization-background", "wallpaper": "ms-settings:personalization-background",
    "colors": "ms-settings:colors", "themes": "ms-settings:themes", "lock screen": "ms-settings:lockscreen",
    "taskbar": "ms-settings:taskbar", "mouse": "ms-settings:mousetouchpad", "touchpad": "ms-settings:devices-touchpad",
    "keyboard": "ms-settings:keyboard", "printers": "ms-settings:printers", "time": "ms-settings:dateandtime",
    "date": "ms-settings:dateandtime", "language": "ms-settings:regionlanguage", "privacy": "ms-settings:privacy",
    "microphone": "ms-settings:privacy-microphone", "camera": "ms-settings:privacy-webcam",
    "windows update": "ms-settings:windowsupdate", "update": "ms-settings:windowsupdate",
    "accounts": "ms-settings:yourinfo", "about": "ms-settings:about", "vpn": "ms-settings:network-vpn",
    "hotspot": "ms-settings:network-mobilehotspot", "airplane mode": "ms-settings:network-airplanemode",
    "focus": "ms-settings:quiethours", "do not disturb": "ms-settings:quiethours",
    "gaming": "ms-settings:gaming-gamebar", "accessibility": "ms-settings:easeofaccess",
}


def open_settings_page(page: str) -> str:
    """Opens a Windows Settings page, e.g. wifi, bluetooth, display, sound, update, wallpaper."""
    key = re.sub(r"\s*settings?$", "", str(page).lower().strip(" .!?"))
    uri = SETTINGS_PAGES.get(key)
    if not uri:
        match = next((k for k in SETTINGS_PAGES if k in key or key in k), None) if key else None
        uri = SETTINGS_PAGES[match] if match else "ms-settings:"
    os.startfile(uri)
    return f"Opened {key or 'Windows'} settings."


def set_dark_mode(enabled: bool = True) -> str:
    """Switches Windows apps and system theme to dark (True) or light (False) mode."""
    import winreg
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() not in ("false", "off", "no", "light", "0")
    value = 0 if enabled else 1
    path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as key:
        winreg.SetValueEx(key, "AppsUseLightTheme", 0, winreg.REG_DWORD, value)
        winreg.SetValueEx(key, "SystemUsesLightTheme", 0, winreg.REG_DWORD, value)
    # Tell running apps the color scheme changed.
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "ImmersiveColorSet", 0x0002, 1000, None)
    return f"Switched to {'dark' if enabled else 'light'} mode."


def set_brightness(level: int) -> str:
    """Sets screen brightness 0-100 (works on laptops and supported monitors)."""
    level = max(0, min(100, int(float(level))))
    script = f"(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods).WmiSetBrightness(1,{level})"
    result = _run(["powershell", "-NoProfile", "-Command", script])
    if result.returncode == 0 and not result.stderr.strip():
        return f"Brightness set to {level} percent."
    return "This display doesn't allow software brightness control. Use the monitor buttons instead."


def take_screenshot() -> str:
    """Takes a full screenshot and saves it to Pictures\\Screenshots."""
    _hotkey("win", "printscreen")
    return "Screenshot saved to your Screenshots folder."


def snip_screen() -> str:
    """Opens the snipping overlay to capture part of the screen."""
    _hotkey("win", "shift", "s")
    return "Select the area to capture."


# ---------------------------------------------------------------- windows & desktops

def snap_window(direction: str) -> str:
    """Snaps the active window left, right, up (maximize) or down (restore/minimize)."""
    direction = str(direction).lower().strip()
    if direction not in ("left", "right", "up", "down"):
        return "Direction must be left, right, up or down."
    _hotkey("win", direction, focus=True)
    return f"Snapped the window {direction}."


def move_window_to_other_monitor() -> str:
    """Moves the active window to the next monitor."""
    _hotkey("win", "shift", "right", focus=True)
    return "Moved the window to the other monitor."


def switch_window() -> str:
    """Switches to the previously used window (Alt+Tab)."""
    _hotkey("alt", "tab")
    return "Switched windows."


def list_open_windows() -> str:
    """Lists the titles of open application windows."""
    import win32gui
    titles = []

    def collect(hwnd, _):
        title = win32gui.GetWindowText(hwnd)
        if win32gui.IsWindowVisible(hwnd) and title and title not in ("Program Manager", "Epsilon"):
            if not win32gui.GetWindow(hwnd, 4):  # skip owned popups
                titles.append(title)
    win32gui.EnumWindows(collect, None)
    return ("Open windows: " + "; ".join(titles[:15]) + ".") if titles else "No application windows are open."


def new_virtual_desktop() -> str:
    """Creates and switches to a new virtual desktop."""
    _hotkey("win", "ctrl", "d")
    return "Created a new desktop."


def switch_virtual_desktop(direction: str = "right") -> str:
    """Switches to the virtual desktop on the left or right."""
    direction = "left" if "left" in str(direction).lower() or "prev" in str(direction).lower() else "right"
    _hotkey("win", "ctrl", direction)
    return f"Switched to the desktop on the {direction}."


def close_virtual_desktop() -> str:
    """Closes the current virtual desktop."""
    _hotkey("win", "ctrl", "f4")
    return "Closed this desktop."


SHELL_PANELS = {
    "start": (("win",), "Opened the Start menu."),
    "task view": (("win", "tab"), "Opened task view."),
    "notifications": (("win", "n"), "Opened notifications."),
    "quick settings": (("win", "a"), "Opened quick settings."),
    "clipboard history": (("win", "v"), "Opened clipboard history."),
    "emoji": (("win", "."), "Opened the emoji panel."),
    "run": (("win", "r"), "Opened the run dialog."),
    "search": (("win", "s"), "Opened Windows search."),
    "voice typing": (("win", "h"), "Started voice typing."),
    "widgets": (("win", "w"), "Opened widgets."),
    "file explorer": (("win", "e"), "Opened File Explorer."),
    "system": (("win", "pause"), "Opened system information."),
    "game bar": (("win", "g"), "Opened the game bar."),
    "magnifier": (("win", "+"), "Turned on the magnifier."),
}


def open_shell_panel(panel: str) -> str:
    """Opens a Windows panel: start, task view, notifications, quick settings, clipboard history, emoji, run, search, voice typing, widgets."""
    key = str(panel).lower().strip(" .!?")
    match = SHELL_PANELS.get(key) or next((v for k, v in SHELL_PANELS.items() if k in key), None)
    if not match:
        return f"I don't know the {panel} panel."
    _hotkey(*match[0])
    return match[1]


# ---------------------------------------------------------------- browser & editor helpers

def zoom(direction: str = "in") -> str:
    """Zooms the active app in, out, or resets to 100 percent."""
    direction = str(direction).lower()
    key = "0" if "reset" in direction or "normal" in direction else ("-" if "out" in direction else "=")
    _hotkey("ctrl", key, focus=True)
    return "Reset zoom." if key == "0" else f"Zoomed {'out' if key == '-' else 'in'}."


def refresh_page() -> str:
    """Refreshes/reloads the current page (F5)."""
    _hotkey("f5", focus=True)
    return "Refreshed."


def go_back() -> str:
    """Goes back in the browser or File Explorer."""
    _hotkey("alt", "left", focus=True)
    return "Went back."


def go_forward() -> str:
    """Goes forward in the browser or File Explorer."""
    _hotkey("alt", "right", focus=True)
    return "Went forward."


def reopen_closed_tab() -> str:
    """Reopens the last closed browser tab."""
    _hotkey("ctrl", "shift", "t", focus=True)
    return "Reopened the last tab."


def next_tab() -> str:
    """Switches to the next tab."""
    _hotkey("ctrl", "tab", focus=True)
    return "Next tab."


def previous_tab() -> str:
    """Switches to the previous tab."""
    _hotkey("ctrl", "shift", "tab", focus=True)
    return "Previous tab."


def new_window() -> str:
    """Opens a new window of the active app (Ctrl+N)."""
    _hotkey("ctrl", "n", focus=True)
    return "Opened a new window."


def find_on_page(text: str) -> str:
    """Finds text in the current page or document (Ctrl+F)."""
    from . import desktop
    _hotkey("ctrl", "f", focus=True)
    time.sleep(0.3)
    desktop.paste_into_focused(str(text))
    pyautogui.press("enter")
    return f"Searching the page for {text}."


def print_document() -> str:
    """Opens the print dialog for the active document or page."""
    _hotkey("ctrl", "p", focus=True)
    return "Opened the print dialog."


def format_text(style: str) -> str:
    """Toggles bold, italic, underline, or strikethrough on selected text."""
    keys = {"bold": "b", "italic": "i", "underline": "u"}
    style = str(style).lower().strip()
    if style.startswith("strike"):
        _hotkey("alt", "shift", "5", focus=True)
        return "Toggled strikethrough."
    if style not in keys:
        return "Style must be bold, italic, underline or strikethrough."
    _hotkey("ctrl", keys[style], focus=True)
    return f"Toggled {style}."


def new_line(count: int = 1) -> str:
    """Presses Enter one or more times in the active window."""
    pyautogui.press("enter", presses=max(1, min(20, int(count))))
    return "Added a new line."


def delete_last_words(count: int = 1) -> str:
    """Deletes the last N words before the cursor."""
    for _ in range(max(1, min(50, int(count)))):
        pyautogui.hotkey("ctrl", "backspace")
    return f"Deleted {count} word{'s' if int(count) != 1 else ''}."


def save_file_as(filename: str) -> str:
    """Saves the active document under a new file name (Save As)."""
    from . import desktop
    title = desktop.get_active_window().lower()
    if title.endswith("word"):
        _hotkey("f12", focus=True)  # Word's classic Save As dialog
    else:
        _hotkey("ctrl", "shift", "s", focus=True)
    time.sleep(1.2)
    pyautogui.hotkey("ctrl", "a")
    desktop.paste_into_focused(str(filename))
    pyautogui.press("enter")
    return f"Saved as {filename}."


# ---------------------------------------------------------------- mouse

def _screen_point(x, y):
    width, height = pyautogui.size()
    x, y = float(x), float(y)
    # Values between 0 and 1 are treated as screen fractions.
    if 0 <= x <= 1 and 0 <= y <= 1:
        x, y = x * width, y * height
    return int(max(0, min(width - 1, x))), int(max(0, min(height - 1, y)))


def move_mouse(x: float, y: float) -> str:
    """Moves the mouse to pixel coordinates (or 0-1 screen fractions)."""
    px, py = _screen_point(x, y)
    pyautogui.moveTo(px, py, duration=0.15)
    return f"Moved the mouse to {px}, {py}."


def click_at(x: float, y: float, button: str = "left", double: bool = False) -> str:
    """Clicks at pixel coordinates (or 0-1 screen fractions) with left/right button."""
    px, py = _screen_point(x, y)
    button = "right" if "right" in str(button).lower() else "left"
    pyautogui.click(px, py, clicks=2 if double else 1, button=button)
    return f"Clicked at {px}, {py}."


def mouse_click(button: str = "left", double: bool = False) -> str:
    """Clicks the mouse at its current position."""
    button = "right" if "right" in str(button).lower() else "left"
    pyautogui.click(clicks=2 if double else 1, button=button)
    return f"{'Double' if double else button.title()} clicked."


# ---------------------------------------------------------------- clipboard

def get_clipboard() -> str:
    """Reads the current clipboard text aloud."""
    import pyperclip
    text = (pyperclip.paste() or "").strip()
    return f"Your clipboard says: {text[:600]}" if text else "The clipboard is empty."


def set_clipboard(text: str) -> str:
    """Copies the given text to the clipboard."""
    import pyperclip
    pyperclip.copy(str(text))
    return "Copied to the clipboard."


def read_selected_text() -> str:
    """Copies and returns the currently selected text."""
    import pyperclip
    previous = pyperclip.paste()
    pyperclip.copy("")
    _hotkey("ctrl", "c", focus=True)
    time.sleep(0.2)
    text = (pyperclip.paste() or "").strip()
    if not text:
        pyperclip.copy(previous)
        return "Nothing is selected."
    return text[:1500]


# ---------------------------------------------------------------- files

def _resolve_folder(folder: str) -> str:
    folder = str(folder or "desktop").strip()
    key = folder.lower().replace("my ", "").replace(" folder", "").strip()
    if key in USER_DIRS:
        return USER_DIRS[key]
    return folder if os.path.isabs(folder) else os.path.join(USER_DIRS["desktop"], folder)


def _find_user_file(name: str, max_depth: int = 4) -> str | None:
    name = str(name).strip().strip('"')
    if os.path.isabs(name) and os.path.exists(name):
        return name
    target = name.lower()
    best = None
    for base in (USER_DIRS["desktop"], USER_DIRS["documents"], USER_DIRS["downloads"],
                 USER_DIRS["pictures"], USER_DIRS["music"], USER_DIRS["videos"]):
        if not os.path.isdir(base):
            continue
        base_depth = base.rstrip(os.sep).count(os.sep)
        for root, dirs, files in os.walk(base):
            if root.count(os.sep) - base_depth >= max_depth:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__")]
            for entry in files + dirs:
                low = entry.lower()
                if low == target or os.path.splitext(low)[0] == target:
                    return os.path.join(root, entry)
                if best is None and target in low:
                    best = os.path.join(root, entry)
    return best


def create_text_file(filename: str, content: str = "", folder: str = "desktop") -> str:
    """Creates a text file with optional content in a folder (default Desktop) and opens it."""
    filename = str(filename).strip()
    if not os.path.splitext(filename)[1]:
        filename += ".txt"
    directory = _resolve_folder(folder)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(str(content))
    os.startfile(path)
    return f"Created {filename} in {os.path.basename(directory)}."


def open_path(path: str) -> str:
    """Opens any file, folder, or program by name or full path."""
    found = _find_user_file(path)
    if not found:
        return f"I couldn't find {path}."
    os.startfile(found)
    return f"Opened {os.path.basename(found)}."


def rename_file(name: str, new_name: str) -> str:
    """Renames a file or folder found in your user folders."""
    found = _find_user_file(name)
    if not found:
        return f"I couldn't find {name}."
    new_name = str(new_name).strip()
    if not os.path.splitext(new_name)[1] and os.path.isfile(found):
        new_name += os.path.splitext(found)[1]
    target = os.path.join(os.path.dirname(found), new_name)
    if os.path.exists(target):
        return f"{new_name} already exists."
    os.rename(found, target)
    return f"Renamed {os.path.basename(found)} to {new_name}."


def move_file(name: str, destination: str) -> str:
    """Moves a file or folder to another folder such as documents, downloads, or desktop."""
    import shutil
    found = _find_user_file(name)
    if not found:
        return f"I couldn't find {name}."
    directory = _resolve_folder(destination)
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, os.path.basename(found))
    if os.path.exists(target):
        return f"{os.path.basename(found)} already exists there."
    shutil.move(found, target)
    return f"Moved {os.path.basename(found)} to {os.path.basename(directory)}."


def delete_file(name: str) -> str:
    """Moves a file or folder to the recycle bin (needs confirmation)."""
    found = _find_user_file(name)
    if not found:
        return f"I couldn't find {name}."
    from win32com.shell import shell, shellcon
    flags = shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI
    code, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, found, None, flags, None, None))
    if code or aborted:
        return f"Couldn't delete {os.path.basename(found)}."
    return f"Moved {os.path.basename(found)} to the recycle bin."


def list_folder(folder: str = "desktop") -> str:
    """Lists the files in a folder such as desktop, documents, or downloads."""
    directory = _resolve_folder(folder)
    if not os.path.isdir(directory):
        return f"{folder} isn't a folder."
    entries = sorted(os.listdir(directory), key=lambda e: os.path.getmtime(os.path.join(directory, e)), reverse=True)
    entries = [e for e in entries if not e.startswith(".") and e.lower() != "desktop.ini"]
    if not entries:
        return f"{os.path.basename(directory)} is empty."
    return f"{os.path.basename(directory)} has {len(entries)} items. Most recent: " + ", ".join(entries[:10]) + "."


# ---------------------------------------------------------------- processes & system info

def list_running_apps() -> str:
    """Lists the apps currently running with visible windows."""
    return list_open_windows()


def force_quit_app(name: str) -> str:
    """Force-kills an app that is frozen (needs confirmation)."""
    exe = re.sub(r"\s+", "", str(name).lower().strip(" .!?"))
    if not exe.endswith(".exe"):
        exe += ".exe"
    killed = 0
    if psutil:
        for proc in psutil.process_iter(["name"]):
            if (proc.info.get("name") or "").lower() == exe:
                try:
                    proc.kill()
                    killed += 1
                except Exception:
                    pass
    return f"Force quit {name}." if killed else f"No running process named {exe}."


def get_battery_status() -> str:
    """Reports battery percentage and charging state."""
    battery = psutil.sensors_battery() if psutil else None
    if not battery:
        return "This PC has no battery."
    state = "charging" if battery.power_plugged else "on battery"
    return f"Battery is at {battery.percent:.0f} percent and {state}."


def get_disk_space() -> str:
    """Reports free space on each drive."""
    parts = []
    for part in psutil.disk_partitions() if psutil else []:
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except Exception:
            continue
        parts.append(f"{part.device[:2]} has {usage.free / 1e9:.0f} gigabytes free of {usage.total / 1e9:.0f}")
    return ("; ".join(parts) + ".") if parts else "I couldn't read the drives."


def get_ip_address() -> str:
    """Reports the PC's local network IP address."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
    except OSError:
        ip = socket.gethostbyname(socket.gethostname())
    return f"Your local IP address is {ip}."


def get_uptime() -> str:
    """Reports how long the PC has been running."""
    seconds = time.time() - psutil.boot_time() if psutil else 0
    hours, minutes = int(seconds // 3600), int(seconds % 3600 // 60)
    return f"The computer has been on for {hours} hours and {minutes} minutes."


# ---------------------------------------------------------------- web & math

def youtube_search(query: str) -> str:
    """Searches YouTube for a video."""
    webbrowser.open("https://www.youtube.com/results?search_query=" + quote_plus(str(query)))
    return f"Searching YouTube for {query}."


def open_maps(place: str) -> str:
    """Opens Google Maps for a place or directions."""
    webbrowser.open("https://www.google.com/maps/search/" + quote_plus(str(place)))
    return f"Opened maps for {place}."


def translate_text(text: str, language: str = "english") -> str:
    """Opens Google Translate for the text into the language."""
    webbrowser.open(f"https://translate.google.com/?sl=auto&tl={quote_plus(str(language))}&text={quote_plus(str(text))}")
    return f"Opened a translation into {language}."


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv,
        ast.USub: operator.neg, ast.UAdd: operator.pos}


def calculate(expression: str) -> str:
    """Calculates a math expression such as 12*7+3 or 2**10."""
    text = str(expression).lower()
    for word, symbol in (("plus", "+"), ("minus", "-"), ("times", "*"), ("multiplied by", "*"),
                         ("divided by", "/"), ("over", "/"), ("to the power of", "**"), ("x", "*"), ("^", "**")):
        text = text.replace(word, symbol)
    text = re.sub(r"[^0-9+\-*/().% ]", "", text)

    def evaluate(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            if isinstance(node.op, ast.Pow) and abs(evaluate(node.right)) > 100:
                raise ValueError("exponent too large")
            return _OPS[type(node.op)](evaluate(node.left), evaluate(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](evaluate(node.operand))
        raise ValueError("unsupported")
    try:
        value = evaluate(ast.parse(text, mode="eval").body)
    except Exception:
        return f"I couldn't calculate {expression}."
    value = round(value, 6)
    return f"That's {int(value) if float(value).is_integer() else value}."


TOOLS = {name: obj for name, obj in list(globals().items())
         if callable(obj) and not name.startswith("_") and getattr(obj, "__module__", None) == __name__
         and name not in {"word_installed", "default_document_app", "launch_blank_word_document"}}
