"""Existing Windows desktop capabilities and deterministic intent routing.

Loaded only inside the awake worker. Voice, lifecycle and UI live in separate modules.
"""
from __future__ import annotations
import os
import re
import time
import json
import ctypes
import difflib
import subprocess
import webbrowser
from datetime import datetime
import numpy as np
try:
    import psutil
except ImportError:
    psutil = None
try:
    import pyautogui
    pyautogui.FAILSAFE = True
except ImportError:
    pyautogui = None
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMORY_FILE = os.path.join(BASE_DIR, 'memory.json')
REMINDERS_FILE = os.path.join(BASE_DIR, 'reminders.json')
_SLEEP_FLAG = False
is_hidden = False

def hide_ui_overlay():
    pass

def show_ui_overlay():
    pass

def _load_memories() -> dict:
    if not os.path.exists(MEMORY_FILE):
        return {}
    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("Saved memories must be a JSON object; existing data was preserved.")
            return data
    except FileNotFoundError:
        return {}


def _save_memories(data: dict):
    from .storage import write_json
    write_json(MEMORY_FILE, data)


def get_all_memories() -> list[str]:
    mem = _load_memories()
    from .memory import current_facts
    return current_facts([str(fact) for fact in reversed(list(mem.values()))])


def remember_fact(fact: str) -> str:
    """Saves a fact, preference, or detail about the user into long-term memory."""
    mem = _load_memories()
    for key, value in list(mem.items()):
        if value == fact:
            # An explicit reaffirmation is newer than a different old preference.
            mem.pop(key)
            mem[key] = value
            _save_memories(mem)
            return f"Remembered that {fact}."
    if fact not in mem.values():
        index = len(mem)
        while f"fact_{index}" in mem:
            index += 1
        key = f"fact_{index}"
        mem[key] = fact
        _save_memories(mem)
        return f"Remembered that {fact}."
    return "Already stored in memory."


def forget_fact(fact_substring: str) -> str:
    """Removes a fact from long-term memory if it matches the substring."""
    mem = _load_memories()
    removed = False
    new_mem = {}
    idx = 0
    for _, v in mem.items():
        if fact_substring.lower() in str(v).lower():
            removed = True
        else:
            new_mem[f"fact_{idx}"] = v
            idx += 1
    if removed:
        _save_memories(new_mem)
        return f"Forgotten fact matching {fact_substring}."
    return f"No memory matching {fact_substring} was found."


# ===========================================================================
# COMPUTER USE & DESKTOP AUTOMATION TOOLS (Inherited & Enhanced from Jarvis)
# ===========================================================================

_ui_elements_cache = {}
_ui_scan_time = 0.0
_easyocr_reader = None

WINDOWS_APPS = {
    "notepad": "notepad.exe",
    "note pad": "notepad.exe",
    "text editor": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "files": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "paint": "mspaint.exe",
    "wordpad": "wordpad.exe",
    "task manager": "taskmgr.exe",
    "control panel": "control.exe",
    "spotify": "spotify:",
    "discord": "discord:",
    "steam": "steam://open/main",
    "settings": "ms-settings:",
    "system settings": "ms-settings:",
    "word": "winword.exe",
    "microsoft word": "winword.exe",
    "excel": "excel.exe",
    "microsoft excel": "excel.exe",
    "powerpoint": "powerpnt.exe",
    "microsoft powerpoint": "powerpnt.exe",
    "outlook": "outlook.exe",
    "teams": "ms-teams:",
    "microsoft teams": "ms-teams:",
    "vlc": "vlc.exe",
    "obs": "obs64.exe",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "code": "code",
    "snipping tool": "ms-screenclip:",
    "camera": "microsoft.windows.camera:",
    "clock": "ms-clock:",
    "photos": "ms-photos:",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
    "maps": "bingmaps:",
    "mail": "outlookmail:",
    "calendar": "outlookcal:",
}

WEB_SHORTCUTS = {
    "youtube": "https://www.youtube.com",
    "you tube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "reddit": "https://www.reddit.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "netflix": "https://www.netflix.com",
    "chatgpt": "https://chatgpt.com",
}

APP_SEARCH_SPECS = {
    "notepad": {"titles": ["notepad", "untitled"], "classes": ["Notepad"], "exes": ["notepad.exe"]},
    "note pad": {"titles": ["notepad", "untitled"], "classes": ["Notepad"], "exes": ["notepad.exe"]},
    "spotify": {"titles": ["spotify"], "classes": [], "exes": ["spotify.exe"]},
    # Opera GX runs as opera.exe and titles its windows "<page> - Opera".
    "opera": {"titles": [" - opera"], "classes": [], "exes": ["opera.exe"]},
    "opera gx": {"titles": [" - opera"], "classes": [], "exes": ["opera.exe"]},
    "opera browser": {"titles": [" - opera"], "classes": [], "exes": ["opera.exe"]},
    "chrome": {"titles": ["google chrome", "chrome"], "classes": [], "exes": ["chrome.exe"]},
    "google chrome": {"titles": ["google chrome", "chrome"], "classes": [], "exes": ["chrome.exe"]},
    "edge": {"titles": ["edge"], "classes": [], "exes": ["msedge.exe"]},
    "microsoft edge": {"titles": ["edge"], "classes": [], "exes": ["msedge.exe"]},
    "word": {"titles": ["word", "document"], "classes": ["OpusApp"], "exes": ["winword.exe"]},
    "microsoft word": {"titles": ["word", "document"], "classes": ["OpusApp"], "exes": ["winword.exe"]},
    "excel": {"titles": ["excel"], "classes": ["XLMAIN"], "exes": ["excel.exe"]},
    "powerpoint": {"titles": ["powerpoint"], "classes": ["PPTFrameClass"], "exes": ["powerpnt.exe"]},
    "vscode": {"titles": ["visual studio code"], "classes": [], "exes": ["code.exe"]},
    "vs code": {"titles": ["visual studio code"], "classes": [], "exes": ["code.exe"]},
    "visual studio code": {"titles": ["visual studio code"], "classes": [], "exes": ["code.exe"]},
    "discord": {"titles": ["discord"], "classes": [], "exes": ["discord.exe"]},
    "calculator": {"titles": ["calculator"], "classes": ["ApplicationFrameWindow"], "exes": ["calculatorapp.exe", "calc.exe"]},
    "calc": {"titles": ["calculator"], "classes": ["ApplicationFrameWindow"], "exes": ["calculatorapp.exe", "calc.exe"]},
    "explorer": {"titles": ["file explorer", "explorer"], "classes": ["CabinetWClass"], "exes": ["explorer.exe"]},
    "file explorer": {"titles": ["file explorer", "explorer"], "classes": ["CabinetWClass"], "exes": ["explorer.exe"]},
    "settings": {"titles": ["settings"], "classes": ["ApplicationFrameWindow"], "exes": ["systemsettings.exe"]},
    "cmd": {"titles": ["command prompt", "cmd.exe"], "classes": ["ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"], "exes": ["cmd.exe", "windowsterminal.exe"]},
    "terminal": {"titles": ["terminal", "powershell", "command prompt"], "classes": ["CASCADIA_HOSTING_WINDOW_CLASS"], "exes": ["windowsterminal.exe", "powershell.exe"]},
    "task manager": {"titles": ["task manager"], "classes": ["TaskManagerWindow"], "exes": ["taskmgr.exe"]},
    "paint": {"titles": ["paint"], "classes": ["MSPaintApp"], "exes": ["mspaint.exe"]},
}

IGNORED_WINDOW_TITLES = {
    "Epsilon",
    "S.E.V.E.N.",
    "MSCTFIME UI",
    "Default IME",
    "Program Manager",
    "Windows Input Experience",
    "Settings",  # Only ignored when 0-sized background UWP host
}


def _open_app_names():
    """Friendly names of apps that currently have a window: 'spotify', 'opera', 'discord'..."""
    names = set()
    try:
        import win32gui, win32process

        def collect(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd) or not win32gui.GetWindowText(hwnd):
                return True
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                exe = (psutil.Process(pid).name() or "").lower().removesuffix(".exe")
                if exe and exe not in ("explorer", "applicationframehost", "textinputhost", "python", "pythonw"):
                    names.add(exe)
            except Exception:
                pass
            return True
        win32gui.EnumWindows(collect, None)
    except Exception:
        pass
    return names


def resolve_app_name(app_name: str) -> str:
    """Maps a misheard or loose app name to a known one ('OperaJax'/'OpenRGX' -> 'opera gx',
    'spotifi' -> 'spotify'). Apps with an open window are preferred. Unknown names pass through."""
    from difflib import SequenceMatcher
    clean = re.sub(r"^(?:the|my|a|an)\s+|\s+(?:app|application|program|window|browser|for me|please)$", "",
                   str(app_name or "").lower().strip(" .,!?")).strip()
    if not clean or clean in WINDOWS_APPS or clean in APP_SEARCH_SPECS or clean in WEB_SHORTCUTS:
        return clean
    squash = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    target = squash(clean)
    open_now = _open_app_names()
    from .understanding import phonetic
    sound = phonetic(clean)
    best, best_score = clean, 0.0
    for known in set(WINDOWS_APPS) | set(APP_SEARCH_SPECS) | open_now:
        score = SequenceMatcher(None, target, squash(known)).ratio()
        if len(sound) >= 3 and len(phonetic(known)) >= 3:  # 'Oprah Jicks' sounds like 'Opera GX'
            score = max(score, SequenceMatcher(None, sound, phonetic(known)).ratio() - 0.02)
        score += 0.05 if known in open_now else 0
        if score > best_score:
            best, best_score = known, score
    return best if best_score >= 0.78 else clean


def _find_app_window(app_name: str) -> tuple[int | None, str]:
    """
    Finds a visible top-level window matching `app_name` by checking:
    1. Window ClassName (e.g. 'Notepad' on Windows 11 even when tab title is 'Untitled')
    2. Owning process executable name (e.g. 'spotify.exe' even when window title is 'Artist - Song')
    3. Window Title substring match
    Returns (hwnd, window_title) or (None, "").
    """
    try:
        import win32gui, win32process
        clean_name = re.sub(r"^(the|my|this|a|an)\s+|\s+(app|application|window|program)$", "", str(app_name).lower().strip())
        clean_name = clean_name.removesuffix(".exe").strip()  # the planner often passes process names
        spec = APP_SEARCH_SPECS.get(clean_name, {
            "titles": [clean_name] if clean_name else [],
            "classes": [],
            "exes": [f"{clean_name}.exe"] if clean_name else [],
        })

        candidates = []

        def enum_cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd) or ""
            if title in ("Epsilon", "S.E.V.E.N.", "MSCTFIME UI", "Default IME", "Program Manager", "Windows Input Experience"):
                return True
            try:
                rect = win32gui.GetWindowRect(hwnd)
                w, h = rect[2] - rect[0], rect[3] - rect[1]
                # Minimized windows are parked as a ~160x28 strip; they are real app windows
                # ("pull up Spotify" while it is minimized), so only filter tiny non-minimized ones.
                if (w < 80 or h < 60) and not win32gui.IsIconic(hwnd):
                    return True
            except Exception:
                pass

            cls_name = ""
            try:
                cls_name = win32gui.GetClassName(hwnd) or ""
            except Exception:
                pass

            exe_name = ""
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid and psutil:
                    exe_name = (psutil.Process(pid).name() or "").lower()
            except Exception:
                pass

            score = 0
            # UWP apps (Calculator, Settings, Photos...) all share ApplicationFrameWindow, including hidden
            # zero-title hosts; only credit ApplicationFrameWindow when the window title actually matches.
            if cls_name and any(cls_name.lower() == c.lower() for c in spec["classes"]):
                if cls_name.lower() == "applicationframewindow":
                    if title and any(t in title.lower() for t in spec["titles"] if t):
                        score += 100
                else:
                    score += 100
            if exe_name and any(exe_name == e.lower() for e in spec["exes"]):
                if title.strip():
                    score += 90
                else:
                    score += 40
            if title and any(t in title.lower() for t in spec["titles"] if t):
                score += 80

            if score > 0:
                candidates.append((score, hwnd, title or cls_name or exe_name))
            return True

        win32gui.EnumWindows(enum_cb, None)
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            _, best_hwnd, best_title = candidates[0]
            return best_hwnd, best_title
    except Exception as e:
        print(f"[WindowSearch] Error finding '{app_name}': {e}")
    return None, ""


def _force_foreground_window(hwnd: int) -> bool:
    """
    Reliably restores and brings `hwnd` to the foreground with keyboard focus,
    bypassing Windows 10/11's ForegroundLockTimeout when called from a background thread.
    """
    if not hwnd:
        return False
    try:
        import win32gui, win32con, win32api, win32process
        if not win32gui.IsWindow(hwnd):
            return False

        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.15)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)

        fg_hwnd = win32gui.GetForegroundWindow()
        if fg_hwnd == hwnd:
            return True

        # Tap VK_MENU (Alt) to unlock Windows SetForegroundWindow restriction for background threads
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_EXTENDEDKEY | 0, 0)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_EXTENDEDKEY | win32con.KEYEVENTF_KEYUP, 0)

        fg_thread = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0
        target_thread = win32process.GetWindowThreadProcessId(hwnd)[0]
        current_thread = win32api.GetCurrentThreadId()

        attached_fg = False
        attached_tgt = False
        try:
            if fg_thread and fg_thread != current_thread:
                attached_fg = bool(ctypes.windll.user32.AttachThreadInput(current_thread, fg_thread, True))
            if target_thread and target_thread != current_thread:
                attached_tgt = bool(ctypes.windll.user32.AttachThreadInput(current_thread, target_thread, True))

            ctypes.windll.user32.BringWindowToTop(hwnd)
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            ctypes.windll.user32.SetFocus(hwnd)
        finally:
            if attached_fg:
                ctypes.windll.user32.AttachThreadInput(current_thread, fg_thread, False)
            if attached_tgt:
                ctypes.windll.user32.AttachThreadInput(current_thread, target_thread, False)

        time.sleep(0.15)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception as e:
        print(f"[WindowFocus] Warning focusing hwnd {hwnd}: {e}")
        return False


def _get_target_app_window():
    """Returns the HWND of the topmost visible user application window (skipping Epsilon's overlay)."""
    try:
        import win32gui, win32con

        def is_valid(h):
            if not win32gui.IsWindowVisible(h):
                return False
            title = win32gui.GetWindowText(h)
            if not title or title in ("Epsilon", "S.E.V.E.N.", "MSCTFIME UI", "Default IME", "Program Manager", "Windows Input Experience"):
                return False
            return True

        hwnd = win32gui.GetForegroundWindow()
        if not is_valid(hwnd):
            hwnd = win32gui.GetTopWindow(None)
            while hwnd:
                if is_valid(hwnd):
                    break
                hwnd = win32gui.GetWindow(hwnd, win32con.GW_HWNDNEXT)
        return hwnd
    except Exception:
        return None


def scan_active_ui() -> str:
    """
    Scans the currently active window and returns a numbered list of all clickable buttons, links, and text boxes.
    Always run this first before trying to click or type into a specific ID.
    """
    global _ui_elements_cache, _easyocr_reader, _ui_scan_time
    _ui_scan_time = time.monotonic()
    _ui_elements_cache.clear()

    target_hwnd = _get_target_app_window()
    window_name = "Unknown"
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():    
            if target_hwnd:
                try:
                    window = auto.ControlFromHandle(target_hwnd)
                except Exception:
                    window = auto.GetForegroundControl()
            else:
                window = auto.GetForegroundControl()

            window_name = window.Name if window else "Unknown"
            result = f"Active Window: {window_name}\n\nClickable Elements:\n"

            clickable_types = [
                auto.ControlType.ButtonControl,
                auto.ControlType.EditControl,
                auto.ControlType.MenuItemControl,
                auto.ControlType.HyperlinkControl,
                auto.ControlType.ListItemControl,
                auto.ControlType.TabItemControl,
                auto.ControlType.DocumentControl,
                auto.ControlType.CheckBoxControl,
                auto.ControlType.ComboBoxControl,
            ]
            element_id = 1
            start_time = time.time()

            for control, _depth in auto.WalkControl(window, maxDepth=14):
                if time.time() - start_time > 3.0 or element_id > 80:
                    if element_id > 80:
                        result += "\n... [TRUNCATED - Too many elements on screen]\n"
                    break

                if control.ControlType in clickable_types:
                    try:
                        if control.IsOffscreen:
                            continue
                        rect = control.BoundingRectangle
                        if rect.width() > 0 and rect.height() > 0:
                            name = (
                                control.Name
                                or control.AutomationId
                                or control.ClassName
                                or "Unnamed Element"
                            )
                            if name == "Unnamed Element" and rect.width() < 5:
                                continue

                            cx = int((rect.left + rect.right) / 2)
                            cy = int((rect.top + rect.bottom) / 2)
                            _ui_elements_cache[str(element_id)] = {
                                "type": "uia",
                                "name": str(name),
                                "control_type": str(control.ControlTypeName),
                                "hwnd": int(target_hwnd) if target_hwnd else 0,
                                "x": cx,
                                "y": cy,
                            }
                            control_type_name = control.ControlTypeName
                            result += f"[ID: {element_id}] '{name}' ({control_type_name})\n"
                            element_id += 1
                    except Exception:
                        pass

            if element_id > 1:
                return result
    except ImportError:
        pass
    except Exception as e:
        print(f"[ComputerUse] UIA scan warning: {e}")

    # Visual OCR Fallback
    result = f"Active Window: {window_name}\n(Visual OCR Fallback)\n\nVisible Text Elements:\n"
    try:
        import easyocr
        if _easyocr_reader is None:
            _easyocr_reader = easyocr.Reader(["en"], gpu=False)

        img = pyautogui.screenshot()
        img_np = np.array(img)
        ocr_results = _easyocr_reader.readtext(img_np)

        element_id = 1
        for bbox, text, prob in ocr_results:
            if prob > 0.4 and len(text.strip()) > 0:
                x_center = int((bbox[0][0] + bbox[2][0]) / 2)
                y_center = int((bbox[0][1] + bbox[2][1]) / 2)
                _ui_elements_cache[str(element_id)] = {
                    "type": "coord",
                    "name": text,
                    "hwnd": int(target_hwnd) if target_hwnd else 0,
                    "x": x_center,
                    "y": y_center,
                }
                result += f"[ID: {element_id}] '{text}'\n"
                element_id += 1

        if element_id == 1:
            return f"Active Window: {window_name}\nNo clickable UI elements found on screen."
        return result
    except ImportError:
        return f"Active Window: {window_name}\nNo standard UI elements found."
    except Exception as e:
        return f"Active Window: {window_name}\nUI scan error: {e}"


def click_element(element_id: str) -> str:
    """Clicks an element on the screen by its ID obtained from scan_active_ui."""
    element_id = str(element_id).strip()
    if element_id not in _ui_elements_cache:
        return f"Element ID {element_id} not found. Run scan_active_ui first."

    if time.monotonic() - _ui_scan_time > 15:
        return "The screen scan is stale. Please name the element so I can scan again."
    data = _ui_elements_cache[element_id]
    try:
        if data.get("hwnd"):
            _force_foreground_window(data["hwnd"])
        x, y = data["x"], data["y"]
        try:
            import uiautomation as auto
            with auto.UIAutomationInitializerInThread():
                ctrl = auto.ControlFromPoint(x, y)
                if ctrl:
                    ctrl.Click(simulateMove=True)
                    return f"Clicked {data['name']} successfully."
        except Exception:
            pass
        pyautogui.moveTo(x, y, duration=0.16)
        time.sleep(0.08)
        pyautogui.click(x, y)
        return f"Clicked {data['name']} successfully."
    except Exception as e:
        return f"Failed to click element: {e}"


def type_into_element(element_id: str, text: str, submit: bool = True) -> str:
    """Clicks a text box by its ID and types the specified text into it."""
    element_id = str(element_id).strip()
    if element_id not in _ui_elements_cache:
        return f"Element ID {element_id} not found. Run scan_active_ui first."

    if time.monotonic() - _ui_scan_time > 15:
        return "The screen scan is stale. Please name the element so I can scan again."
    data = _ui_elements_cache[element_id]
    try:
        if data.get("hwnd"):
            _force_foreground_window(data["hwnd"])
        x, y = data["x"], data["y"]
        pyautogui.moveTo(x, y, duration=0.16)
        time.sleep(0.08)
        pyautogui.click(x, y)
        time.sleep(0.15)
        try:
            import pyperclip
            pyperclip.copy(str(text))
            time.sleep(0.05)
            pyautogui.hotkey("ctrl", "v")
        except Exception:
            pyautogui.write(str(text), interval=0.015)
        if submit:
            time.sleep(0.1)
            pyautogui.press("enter")
        return f"Typed {text} into {data['name']}."
    except Exception as e:
        return f"Failed to type into element: {e}"


def _get_best_match(description: str):
    """Internal helper to scan UI and fuzzy-match the best element."""
    scan_active_ui()
    if not _ui_elements_cache:
        return None

    names = []
    id_map = {}
    for eid, data in _ui_elements_cache.items():
        name = str(data.get("name", "")).strip().lower()
        if name:
            names.append(name)
            if name not in id_map:
                id_map[name] = eid

    desc_lower = str(description).strip().lower()
    if desc_lower in id_map:
        return id_map[desc_lower]

    if len(desc_lower) >= 3:
        for name, eid in id_map.items():
            if desc_lower in name:
                return eid

    matches = difflib.get_close_matches(desc_lower, names, n=1, cutoff=0.55)
    if matches:
        return id_map[matches[0]]
    return None


def find_and_click_element(description: str) -> str:
    """Instantly finds and clicks a UI element matching the description (e.g. 'search bar' or 'play button')."""
    best_id = _get_best_match(description)
    if best_id:
        return click_element(best_id)
    return click_screen_element(description)


def find_and_type_element(description: str, text: str, submit: bool = True) -> str:
    """Instantly finds a text box matching the description and types into it."""
    best_id = _get_best_match(description)
    if best_id:
        return type_into_element(best_id, text, submit)
    return f"Could not find any text box matching {description}."


def click_screen_element(element_name: str, window_title: str = "") -> str:
    """Finds and clicks a visible UI element by its accessible name using pywinauto."""
    try:
        from pywinauto import Application

        if window_title:
            app = Application(backend="uia").connect(title_re=f".*{re.escape(window_title)}.*")
        else:
            hwnd = _get_target_app_window()
            if not hwnd:
                return f"Could not find element {element_name}."
            _force_foreground_window(hwnd)
            app = Application(backend="uia").connect(handle=hwnd)

        win = app.top_window()
        for ctrl_type in ["Button", "Hyperlink", "MenuItem", "TabItem", "CheckBox", "ListItem", None]:
            try:
                kwargs = {"title_re": f"(?i).*{re.escape(element_name)}.*", "found_index": 0}
                if ctrl_type:
                    kwargs["control_type"] = ctrl_type
                el = win.child_window(**kwargs)
                el.click_input()
                return f"Clicked {element_name}."
            except Exception:
                continue
        return f"Could not find any element matching {element_name}."
    except Exception as e:
        return f"Could not find element {element_name}: {e}"


def open_application(app_name: str) -> str:
    """Opens a Windows application or web shortcut directly and brings its window to the foreground."""
    clean = re.sub(
        r"^(?:the|my|a|an)\s+|\s+(?:app|application|program|window|for me|please)$",
        "",
        str(app_name).lower().strip(" .,!?"),
    ).strip()

    if not clean:
        return "Please specify which application to open."

    # 0. Documents: "open a document" / "open word" go straight to a blank, ready-to-type page.
    if clean in DOCUMENT_ALIASES or clean in ("word", "microsoft word", "ms word", "notepad"):
        try:
            _, label = prepare_writing_target(clean, new_document=clean not in ("notepad",))
            return f"Opened a new document in {label}." if clean in DOCUMENT_ALIASES else f"Opened {label}."
        except Exception as e:
            print(f"[OpenApp] Document launch failed for '{clean}': {e}")

    # 0b. Windows Settings pages ("open bluetooth settings")
    if clean.endswith(" settings") and clean not in ("settings", "system settings"):
        from .computer import open_settings_page
        return open_settings_page(clean)
    # 1. Check popular web shortcuts (e.g. "open youtube", "open gmail")
    if clean in WEB_SHORTCUTS:
        webbrowser.open(WEB_SHORTCUTS[clean])
        return f"Opened {clean.title()} in your browser."

    # 1b. Already running (even minimized): bring that window back instead of launching a second copy.
    clean = resolve_app_name(clean)
    if not re.search(r"\bnew (?:window|instance)\b", str(app_name).lower()):
        hwnd, title = _find_app_window(clean)
        if hwnd and _force_foreground_window(hwnd):
            return f"Brought {title or clean.title()} to the front."

    # 2. Direct OS launch via WINDOWS_APPS registry
    target = WINDOWS_APPS.get(clean)
    if target:
        try:
            if target.endswith(":") or "://" in target:
                os.startfile(target)
            elif target == "code":
                subprocess.Popen("code", shell=True)
            else:
                try:
                    os.startfile(target)
                except OSError:
                    subprocess.Popen(target, shell=True)

            # Wait briefly for window to appear and focus it
            for _ in range(12):
                time.sleep(0.2)
                hwnd, _ = _find_app_window(clean)
                if hwnd:
                    _force_foreground_window(hwnd)
                    break
            return f"Opened {app_name}."
        except Exception as e:
            print(f"[OpenApp] Direct launch fallback for '{clean}': {e}")

    # 3. Fallback: Windows Start Menu Search
    try:
        pyautogui.press("win")
        time.sleep(0.55)
        pyautogui.write(clean, interval=0.03)
        time.sleep(0.75)
        pyautogui.press("enter")
        for _ in range(12):
            time.sleep(0.25)
            hwnd, _ = _find_app_window(clean)
            if hwnd:
                _force_foreground_window(hwnd)
                break
        return f"Opened {app_name}."
    except Exception as e:
        return f"Failed to open {app_name}: {e}"


def close_application(app_name: str) -> str:
    """Gracefully closes a Windows application by matching its window, class, or process name."""
    import win32gui, win32con
    app_name_lower = re.sub(
        r"^(?:the|my|this|a|an)\s+|\s+(?:app|application|window|program|please)$",
        "",
        str(app_name).lower().strip(" .,!?"),
    ).strip()

    try:
        hwnd, found_title = _find_app_window(app_name_lower)
        if hwnd:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            time.sleep(0.25)
            if win32gui.IsWindow(hwnd):
                return f"Asked {found_title or app_name} to close. It may need you to save your work."
            return f"Closed {found_title or app_name}."

        try:
            from pywinauto import Desktop
            windows = Desktop(backend="uia").windows()
            closed_count = 0
            for w in windows:
                if w.is_visible() and w.window_text():
                    title = w.window_text().lower()
                    if app_name_lower in title:
                        try:
                            w.close()
                            closed_count += 1
                        except Exception:
                            pass
            if closed_count > 0:
                return f"Closed {app_name}."
        except Exception:
            pass

        return f"I couldn't find a window for {app_name} to close gracefully."
    except Exception as e:
        return f"Failed to close {app_name}: {e}"


def close_all_windows() -> str:
    """Minimizes/shows desktop or closes all visible non-system windows."""
    try:
        pyautogui.hotkey("win", "d")
        return "Minimized all open windows to show the desktop."
    except Exception as e:
        return f"Failed to minimize windows: {e}"


def switch_to_app(app_name: str) -> str:
    """Switches to an already open application window by name and brings it to the foreground (restores a minimized one)."""
    hwnd, found_title = _find_app_window(app_name)
    if not hwnd:
        hwnd, found_title = _find_app_window(resolve_app_name(app_name))
    if hwnd:
        _force_foreground_window(hwnd)
        return f"Switched to {found_title}."
    return f"No open window matching {app_name} found."


def find_and_open_file(filename: str) -> str:
    """Searches common user directories for the file and opens it."""
    filename_lower = str(filename).lower().strip()
    user_profile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
    search_dirs = [
        os.path.join(user_profile, "Desktop"),
        os.path.join(user_profile, "Documents"),
        os.path.join(user_profile, "Downloads"),
        os.path.join(user_profile, "Pictures"),
    ]
    for search_dir in search_dirs:
        if not os.path.exists(search_dir):
            continue
        for root, _, files in os.walk(search_dir):
            for f in files:
                if filename_lower in f.lower():
                    filepath = os.path.join(root, f)
                    subprocess.Popen(f'start "" "{filepath}"', shell=True)
                    return f"Found and opened {f}."

    subprocess.Popen(f'explorer "search-ms:query={filename}&crumb=location:{user_profile}"', shell=True)
    return f"Opened search window for {filename}."


def _send_media_vk(vk_code: int, times: int = 1):
    """Sends a hardware-level media/volume virtual key event via Win32 keybd_event."""
    import win32api, win32con
    for _ in range(max(1, times)):
        win32api.keybd_event(vk_code, 0, win32con.KEYEVENTF_EXTENDEDKEY | 0, 0)
        time.sleep(0.02)
        win32api.keybd_event(vk_code, 0, win32con.KEYEVENTF_EXTENDEDKEY | win32con.KEYEVENTF_KEYUP, 0)
        if times > 1:
            time.sleep(0.03)


def set_system_volume(level: int) -> str:
    """Sets the master system volume to a specific percentage level from 0 to 100."""
    try:
        level = max(0, min(100, int(level)))
        from pycaw.pycaw import AudioUtilities
        endpoint = AudioUtilities.GetSpeakers().EndpointVolume
        endpoint.SetMasterVolumeLevelScalar(level / 100, None)
        actual = round(endpoint.GetMasterVolumeLevelScalar() * 100)
        if actual != level:
            return f"Volume error: Windows reports {actual} percent after requesting {level}."
        return f"System volume set to {actual} percent."
    except Exception as e:
        return f"Volume error: {e}"


def adjust_system_volume(delta_percent: int = 14) -> str:
    """Increases or decreases the master system volume by delta_percent."""
    try:
        from pycaw.pycaw import AudioUtilities
        current_level = round(AudioUtilities.GetSpeakers().EndpointVolume.GetMasterVolumeLevelScalar() * 100)
        return set_system_volume(current_level + delta_percent)
    except Exception as e:
        return f"Volume adjustment error: {e}"


async def _media_session_action(action, app):
    import asyncio
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    manager = await Manager.request_async()
    non_media = {"notepad", "notepad.exe", "code", "code.exe", "explorer", "explorer.exe",
                 "cmd", "cmd.exe", "powershell", "powershell.exe", "windowsterminal", "calculator"}
    req_app = (app or "").strip()
    if req_app.lower() in non_media:
        req_app = ""  # LLM occasionally echoes the foreground editor; control the active player instead
    session = None
    if req_app:
        sessions = list(manager.get_sessions())
        matches = [s for s in sessions if req_app.casefold() in s.source_app_user_model_id.casefold()]
        if not matches and req_app.lower().endswith(".exe"):
            stem = req_app[:-4]
            matches = [s for s in sessions if stem.casefold() in s.source_app_user_model_id.casefold()]
        session = matches[0] if len(matches) == 1 else None
        if session is None and action in ("pause", "play"):
            # Fallback to the currently active/playing Windows media session (e.g. YouTube in Opera when LLM guessed Spotify).
            playing = [s for s in sessions if s.get_playback_info().playback_status.name.lower() == "playing"]
            session = playing[0] if (action == "pause" and playing) else manager.get_current_session()
            if session is not None:
                req_app = ""
    else:
        session = manager.get_current_session()
    if session is None:
        return "No media session available for " + (req_app or "the current player") + "."
    app = req_app
    def state():
        return session.get_playback_info().playback_status.name.lower()
    async def track():
        try:
            props = await session.try_get_media_properties_async()
            if props.title:
                return f" {props.title}" + (f" by {props.artist}" if props.artist else "")
        except Exception:
            pass
        return ""
    if action == "status":
        return f"{app or 'The active player'} is {state()}{(':' + await track()) if state() == 'playing' else '.'}".rstrip(":")
    target = "playing" if action == "play" else "paused"
    if state() != target:
        accepted = await (session.try_play_async() if action == "play" else session.try_pause_async())
        if not accepted:
            return "Media control failed: the player declined the request."
        for _ in range(5):
            if state() == target:
                break
            await asyncio.sleep(0.1)
    if state() == target:
        if target == "playing":
            now = (await track()).strip()
            if now:
                return f"Playing {now}."
        return f"{app or 'The active player'} is {target}."
    return "Media control failed: playback state did not change."


async def _now_playing_async():
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager
    manager = await Manager.request_async()
    session = manager.get_current_session()
    if session is None:
        return None
    props = await session.try_get_media_properties_async()
    source = (session.source_app_user_model_id or "").lower()
    known = [("spotify", "Spotify"), ("operagx", "Opera GX"), ("opera", "Opera"), ("chrome", "Chrome"),
             ("msedge", "Edge"), ("firefox", "Firefox"), ("brave", "Brave"), ("vlc", "VLC"),
             ("zunemusic", "Media Player"), ("discord", "Discord")]
    app = next((label for key, label in known if key in source.replace(" ", "")), "")
    if not app:
        app = re.sub(r"\.exe$", "", re.split(r"[!\\]", source)[-1], flags=re.I).split(".")[0].title()
    return {"app": app, "title": props.title or "", "artist": props.artist or "",
            "album": props.album_title or "", "status": session.get_playback_info().playback_status.name.lower()}


def now_playing() -> dict | None:
    """Track, artist, player and state of the current Windows media session (read-only), or None."""
    import asyncio
    import threading
    box = {}
    def run():  # its own thread: the caller may already be inside an event loop
        try:
            box["value"] = asyncio.run(asyncio.wait_for(_now_playing_async(), timeout=1.5))
        except Exception:
            box["value"] = None
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(2.0)
    return box.get("value")


def describe_now_playing() -> str:
    """Says what music is playing right now, from the media session (title, artist, player)."""
    info = now_playing()
    if not info or not info.get("title"):
        return "I can't see any media playing right now."
    who = f" by {info['artist']}" if info.get("artist") else ""
    where = f" on {info['app']}" if info.get("app") else ""
    if info.get("status") == "playing":
        return f"That's {info['title']}{who}{where}."
    return f"{info['title']}{who} is {info.get('status') or 'loaded'}{where}."


def control_media(action: str, app: str = "") -> str:
    """
    Media keys: action is playpause, nexttrack, prevtrack, volumeup, volumedown or volumemute.
    action must be one of: playpause, nexttrack, prevtrack, volumeup, volumedown, volumemute
    """
    VK_MAP = {
        "playpause": (0xB3, 1, "Toggled media playback."),
        "nexttrack": (0xB0, 1, "Skipped to the next track."),
        "prevtrack": (0xB1, 1, "Returned to the previous track."),
        "volumeup": (0xAF, 7, "Turned the volume up."),
        "volumedown": (0xAE, 7, "Turned the volume down."),
        "volumemute": (0xAD, 1, "Toggled system mute."),
    }
    action_clean = str(action).lower().strip()
    # Recover cleanly if a small LLM leaks trailing JSON syntax (e.g. "pause}}`user{").
    m_act = re.match(r"^(playpause|nexttrack|prevtrack|volumeup|volumedown|volumemute|play|pause|status)\b", action_clean)
    if m_act and action_clean != m_act.group(1) and any(ch in action_clean for ch in "{}[]`\"'"):
        action_clean = m_act.group(1)
    if action_clean in {"play", "pause", "status"}:
        import asyncio
        try:
            return asyncio.run(asyncio.wait_for(_media_session_action(action_clean, app), timeout=3))
        except Exception as exc:
            return f"Media control failed: {exc}"
    if action_clean in VK_MAP:
        vk, count, msg = VK_MAP[action_clean]
        try:
            _send_media_vk(vk, times=count)
            return msg
        except Exception as e:
            return f"Media control failed: {e}"
    return f"Invalid media action {action}."


def get_system_diagnostics() -> str:
    """Returns current CPU, RAM, and battery system diagnostics."""
    try:
        cpu = psutil.cpu_percent(interval=0.2) if psutil else 0
        ram = psutil.virtual_memory().percent if psutil else 0
        bat = psutil.sensors_battery() if psutil else None
        if bat:
            return f"CPU is at {cpu:.0f} percent, RAM is at {ram:.0f} percent, and battery is at {bat.percent:.0f} percent."
        return f"CPU is at {cpu:.0f} percent and RAM is at {ram:.0f} percent."
    except Exception as e:
        return f"Diagnostics error: {e}"


def get_active_window() -> str:
    """Returns the title of the currently focused window."""
    try:
        import win32gui
        hwnd = _get_target_app_window()
        title = win32gui.GetWindowText(hwnd) if hwnd else ""
        return title or "Desktop"
    except Exception:
        return "Unknown window"


def minimize_window() -> str:
    """Minimizes the currently active window."""
    try:
        import win32gui, win32con
        hwnd = _get_target_app_window()
        if hwnd:
            title = win32gui.GetWindowText(hwnd).rstrip(".")
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            time.sleep(0.08)
            return f"Minimized {title}."
        return "No active window to minimize."
    except Exception as e:
        return f"Failed to minimize: {e}"


def maximize_window() -> str:
    """Maximizes the currently active window."""
    try:
        import win32gui, win32con
        hwnd = _get_target_app_window()
        if hwnd:
            title = win32gui.GetWindowText(hwnd).rstrip(".")
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
            return f"Maximized {title}."
        return "No active window to maximize."
    except Exception as e:
        return f"Failed to maximize: {e}"


def scroll_page(direction: str = "down", distance: str = "medium") -> str:
    """Scrolls the current page up or down. distance: little, medium, large, page or all_the_way (top/bottom)."""
    dist_map = {"little": 3, "medium": 6, "large": 12, "page": 16, "all_the_way": 60}
    direction, distance = str(direction).lower(), str(distance).lower().replace(" ", "_")
    to_end = direction in ("top", "bottom") or distance in ("all_the_way", "all", "top", "bottom", "end", "the_top", "the_bottom")
    if direction == "top" or distance in ("top", "the_top"):
        direction = "up"
    elif direction == "bottom" or distance in ("bottom", "the_bottom", "end"):
        direction = "down"
    notches = dist_map.get(distance, 6)
    sign = 1 if direction == "up" else -1
    try:
        hwnd = _get_target_app_window()
        if hwnd:
            _force_foreground_window(hwnd)
            if not to_end:
                # Windows routes WM_MOUSEWHEEL to the window UNDER the cursor, not the foreground window!
                # If the cursor is sitting on the taskbar, sidebar, or title bar, move it into the content center first.
                try:
                    import win32gui
                    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                    if (right - left) >= 260 and (bottom - top) >= 220:
                        cx, cy = pyautogui.position()
                        in_content = (left + 120 <= cx <= right - 60) and (top + 130 <= cy <= bottom - 60)
                        if not in_content:
                            pyautogui.moveTo((left + right) // 2, (top + bottom) // 2, duration=0.05)
                except Exception:
                    pass
        if to_end:
            # Home/End reach the true top/bottom in one step; wheel clicks often stop short on long pages.
            pyautogui.hotkey("ctrl", "home" if direction == "up" else "end")
            return f"Scrolled to the {'top' if direction == 'up' else 'bottom'}."
        # Send true Windows WHEEL_DELTA (120) multiples so Chromium/Opera GX/Electron never ignore sub-120 deltas.
        for _ in range(notches):
            pyautogui.scroll(sign * 120)
            time.sleep(0.02)
        return f"Scrolled {direction}."
    except Exception as e:
        return f"Scroll failed: {e}"


def type_text(text: str) -> str:
    """Types or pastes the given text at the current cursor position."""
    try:
        hwnd = _get_target_app_window()
        if hwnd:
            _force_foreground_window(hwnd)
        paste_into_focused(str(text))
        return f"Typed {text}."
    except Exception as e:
        return f"Type error: {e}"


def press_key(key: str) -> str:
    """Presses a keyboard key or shortcut such as 'enter', 'esc', 'ctrl+c', 'alt+tab'."""
    try:
        hwnd = _get_target_app_window()
        if hwnd:
            _force_foreground_window(hwnd)
        keys = [k.strip() for k in str(key).lower().split("+") if k.strip()]
        pyautogui.hotkey(*keys)
        return f"Pressed {key}."
    except Exception as e:
        return f"Key press error: {e}"


def open_folder(folder_name: str) -> str:
    """Opens a user folder such as Documents, Downloads, Desktop, Pictures, Music, or Videos."""
    FOLDER_MAP = {
        "documents": "Documents",
        "downloads": "Downloads",
        "desktop": "Desktop",
        "pictures": "Pictures",
        "music": "Music",
        "videos": "Videos",
    }
    key = str(folder_name).lower().strip()
    target = FOLDER_MAP.get(key, folder_name)
    path = os.path.join(os.path.expanduser("~"), target)
    if not os.path.exists(path):
        path = folder_name
    subprocess.Popen(f'explorer "{path}"', shell=True)
    return f"Opened folder {folder_name}."


def open_url(url: str) -> str:
    """Opens a website URL in the default browser."""
    url = str(url).strip()
    if not url.startswith("http"):
        url = "https://" + url
    webbrowser.open(url)
    return f"Opened {url}."


def web_search(query: str) -> str:
    """Opens a Google search in the browser for the given query."""
    encoded = str(query).strip().replace(" ", "+")
    webbrowser.open(f"https://www.google.com/search?q={encoded}")
    return f"Searched the web for {query}."


def create_folder(path: str) -> str:
    """Creates a folder on the Desktop or at the specified path."""
    if not os.path.isabs(path):
        path = os.path.join(os.path.expanduser("~"), "Desktop", path)
    os.makedirs(path, exist_ok=True)
    subprocess.Popen(f'explorer "{path}"', shell=True)
    return f"Created folder {os.path.basename(path)}."


def empty_recycle_bin() -> str:
    """Empties the Windows Recycle Bin."""
    try:
        ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 7)
        return "Recycle Bin emptied."
    except Exception as e:
        return f"Could not empty Recycle Bin: {e}"


def lock_screen() -> str:
    """Locks the Windows workstation immediately."""
    ctypes.windll.user32.LockWorkStation()
    return "Workstation locked."


def save_file() -> str:
    """Saves the current file (Ctrl+S)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "s")
    return "File saved."


def undo_action() -> str:
    """Undoes the last action (Ctrl+Z)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "z")
    return "Undid last action."


def redo_action() -> str:
    """Redoes the last undone action (Ctrl+Y)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "y")
    return "Redid action."


def select_all() -> str:
    """Selects all content in the active window (Ctrl+A)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "a")
    return "Selected all."


def copy_text() -> str:
    """Copies the current selection (Ctrl+C)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "c")
    return "Copied selection."


def paste_text() -> str:
    """Pastes from the clipboard (Ctrl+V)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "v")
    return "Pasted clipboard."


def close_active_tab() -> str:
    """Closes the current browser or editor tab (Ctrl+W)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "w")
    return "Closed active tab."


def open_new_tab() -> str:
    """Opens a new browser tab (Ctrl+T)."""
    hwnd = _get_target_app_window()
    if hwnd:
        _force_foreground_window(hwnd)
    pyautogui.hotkey("ctrl", "t")
    return "Opened new tab."


def get_time() -> str:
    """Returns the current local time."""
    return f"It is {datetime.now().strftime('%I:%M %p')}."


def get_date() -> str:
    """Returns the current date."""
    return f"Today is {datetime.now().strftime('%A, %B %d, %Y')}."


def hide_ui() -> str:
    """Hides the visual Epsilon overlay interface."""
    hide_ui_overlay()
    return "Interface hidden."


def show_ui() -> str:
    """Shows the visual Epsilon overlay interface."""
    show_ui_overlay()
    return "Interface visible."


def enter_sleep_mode() -> str:
    """Puts Epsilon into standby mode until woken up."""
    global _SLEEP_FLAG
    _SLEEP_FLAG = True
    return "Entering standby mode."


def set_reminder(text: str, delay_minutes: float) -> str:
    """Sets a reminder to trigger after delay_minutes."""
    data = []
    if os.path.exists(REMINDERS_FILE):
        try:
            with open(REMINDERS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = []
    try:
        delay_minutes = float(delay_minutes)
    except ValueError:
        return "Delay minutes must be a number."

    data.append({
        "text": str(text),
        "trigger_time": time.time() + (delay_minutes * 60.0),
        "done": False,
    })
    with open(REMINDERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
    return f"Reminder set for {text} in {delay_minutes:g} minutes."


def paste_into_focused(content: str):
    """Pastes text into the focused window via the clipboard (fast, unicode-safe)."""
    import pyperclip
    pyperclip.copy(content)
    time.sleep(0.1)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.1)


def _focus_editor_area(hwnd: int):
    """
    Ensures keyboard focus is placed inside the editable document/text area of `hwnd`
    (such as Windows 11 Notepad's RichEditD2DPT / DocumentControl / EditControl).
    """
    if not hwnd:
        return
    _force_foreground_window(hwnd)
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            win_ctrl = auto.ControlFromHandle(hwnd)
            for ctrl, _ in auto.WalkControl(win_ctrl, maxDepth=10):
                if ctrl.ControlType in (auto.ControlType.DocumentControl, auto.ControlType.EditControl):
                    if not ctrl.IsOffscreen:
                        r = ctrl.BoundingRectangle
                        if r.width() > 60 and r.height() > 40:
                            try:
                                ctrl.SetFocus()
                            except Exception:
                                pass
                            cx = int((r.left + r.right) / 2)
                            cy = int((r.top + r.bottom) / 2)
                            pyautogui.click(cx, cy)
                            time.sleep(0.1)
                            return
    except Exception:
        pass

    # Fallback: click the center of the window's client area
    try:
        import win32gui
        rect = win32gui.GetWindowRect(hwnd)
        cx = int((rect[0] + rect[2]) / 2)
        cy = int((rect[1] + rect[3]) / 2)
        if rect[2] - rect[0] > 100 and rect[3] - rect[1] > 100:
            pyautogui.click(cx, cy)
            time.sleep(0.1)
    except Exception:
        pass


DOCUMENT_ALIASES = ("document", "doc", "new document", "blank document", "word document",
                    "documents", "new doc", "text document", "essay", "page")


def _resolve_writing_target(app_name: str) -> str:
    raw_target = str(app_name or "").strip().lower().removesuffix(".exe").strip()
    target = re.sub(r"^(?:the|my|this|a|an|new|blank)\s+", "", raw_target).strip()
    if target in DOCUMENT_ALIASES or raw_target in DOCUMENT_ALIASES:
        from .computer import default_document_app
        return default_document_app()
    target = re.sub(r"\s+(?:app|application|window|file|document|editor)$", "", target).strip()
    if target in ("microsoft word", "ms word", "word"):
        return "word"
    return target


def prepare_writing_target(app_name: str, new_document: bool = False):
    """Opens/focuses the target app and puts the caret in its editing area. Returns (hwnd, label)."""
    target = _resolve_writing_target(app_name)
    current_aliases = ("", "this", "here", "it", "current", "active", "there")
    hwnd = None

    if target == "word":
        hwnd, _ = _find_app_window("word")
        if not hwnd or new_document:
            from .computer import launch_blank_word_document
            if launch_blank_word_document():
                before = hwnd
                for _ in range(80):  # Word can take several seconds to start.
                    time.sleep(0.2)
                    hwnd, _ = _find_app_window("word")
                    if hwnd and hwnd != before:
                        break
                time.sleep(1.2)
            else:
                target = "notepad"
                hwnd = None
    if target in ("notepad", "note pad", "text editor", "notes"):
        target = "notepad"
        hwnd, _ = _find_app_window("notepad")
        if not hwnd or new_document:
            subprocess.Popen(["notepad.exe"])
            before = hwnd
            for _ in range(30):
                time.sleep(0.15)
                hwnd, _ = _find_app_window("notepad")
                if hwnd and hwnd != before:
                    break
            time.sleep(0.45)
    elif target in current_aliases:
        hwnd = _get_target_app_window()
        if not hwnd:
            hwnd, _ = _find_app_window("notepad")
    elif target != "word":
        hwnd, _ = _find_app_window(target)
        if not hwnd:
            open_application(target)
            for _ in range(40):
                time.sleep(0.2)
                hwnd, _ = _find_app_window(target)
                if hwnd:
                    break
            time.sleep(0.5)
    if hwnd:
        _focus_editor_area(hwnd)
        if target == "notepad" and not new_document:
            pyautogui.hotkey("ctrl", "end")  # append rather than paste mid-text
    labels = {"notepad": "Notepad", "word": "Word"}
    return hwnd, labels.get(target, target.title() if target not in current_aliases else "the active window")


def write_into_app(app_name: str, content: str) -> str:
    """Opens or focuses an app (notepad, word, document, or 'here' for the active window) and writes the given exact text into it."""
    try:
        _, label = prepare_writing_target(app_name)
        paste_into_focused(content)
        return f"Wrote the requested text into {label}."
    except Exception as e:
        return f"Failed to write text: {e}"



def _spotify_running() -> bool:
    try:
        return any((p.info.get("name") or "").lower() == "spotify.exe" for p in psutil.process_iter(["name"]))
    except Exception:
        return False


def _is_spotify_playing(hwnd: int = None) -> tuple[bool, str]:
    """
    Checks whether Spotify is actively playing a track.
    When Spotify is paused/idle on Windows, its window title is 'Spotify Free', 'Spotify Premium', or 'Spotify'.
    When playing a track, its window title changes to 'Artist - Track Name'.
    """
    import win32gui
    if not hwnd:
        hwnd, _ = _find_app_window("spotify")
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False, ""
    title = (win32gui.GetWindowText(hwnd) or "").strip()
    if title and " - " in title and not title.lower().startswith("spotify"):
        return True, title
    return False, title


_SPOTIFY_STOP = frozenset({"the", "and", "for", "with", "feat", "from", "song", "track", "music", "play", "spotify"})
_SPOTIFY_TRANSPORT_NOISE = frozenset({
    "next", "previous", "skip", "skip forward", "skip back", "shuffle", "enable shuffle",
    "disable shuffle", "repeat", "enable repeat", "pause", "mute", "unmute", "queue",
    "now playing", "now playing view", "connect to a device", "lyrics", "full screen",
})


def _spotify_center_bounds(win_rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Returns `(left, top, right, bottom)` for Spotify's main search-results pane, excluding left Library,
    right Now-Playing/Queue sidebar, top search bar, and bottom transport controls."""
    wl, wt, wr, wb = win_rect
    ww = max(1, wr - wl)
    left = wl + max(280, int(ww * 0.22))
    right = wr - (max(260, int(ww * 0.20)) if ww >= 1150 else 16)
    if right <= left + 160:
        right = wr - 16
    top = wt + 110
    bottom = wb - 120
    return left, top, right, bottom


def _spotify_track_matches(track: str, query: str) -> bool:
    """True when the Spotify window title `track` overlaps meaningfully with the requested `query`."""
    t_low = (track or "").strip().lower()
    q_low = (query or "").strip().lower()
    if not t_low or not q_low:
        return False
    if q_low in t_low:
        return True
    q_words = [w for w in re.findall(r"[a-z0-9]+", q_low) if len(w) >= 3 and w not in _SPOTIFY_STOP]
    if not q_words:
        q_words = [w for w in re.findall(r"[a-z0-9]+", q_low) if len(w) >= 2]
    t_words = set(re.findall(r"[a-z0-9]+", t_low))
    if not q_words:
        return False
    return any(w in t_words or w in t_low for w in q_words)


def _trigger_spotify_window_play(hwnd: int, search_query: str = "") -> tuple[bool, str]:
    """
    Uses Windows UIAutomation + keyboard/mouse fallbacks on the Spotify window (`hwnd`)
    to reliably start playback and verifies whether a track started playing via the window title.
    """
    import win32gui
    _force_foreground_window(hwnd)
    time.sleep(0.3)

    # 1. If a search query was used, click ONLY a matching control inside the center search-results pane!
    if search_query:
        try:
            from . import screen_observer
            win_rect = win32gui.GetWindowRect(hwnd)
            c_left, c_top, c_right, c_bottom = _spotify_center_bounds(win_rect)
            q_lower = search_query.lower()
            q_words = [w for w in re.findall(r"[a-z0-9]+", q_lower) if len(w) >= 3 and w not in _SPOTIFY_STOP]

            # Fast single-call COM cache reaches depth 32 (Spotify CEF search rows sit at depth 15-24!)
            elems = screen_observer._cached_uia_elements(hwnd, max_elements=260, budget_s=0.9)
            if elems is None:
                elems = screen_observer._walk_window_elements(hwnd, max_elements=220, budget_s=0.9)

            matched_play = []
            query_matches = []
            for e in elems or ():
                cx, cy = e.center
                if not (c_left < cx < c_right and c_top < cy < c_bottom):
                    continue
                name = (e.name or "").strip()
                if not name:
                    continue
                name_lower = name.lower()
                if name_lower in _SPOTIFY_TRANSPORT_NOISE:
                    continue
                if e.control_type == "ButtonControl" and name_lower.startswith("play "):
                    hits = sum(1 for w in q_words if w in name_lower)
                    if hits > 0 or q_lower in name_lower:
                        matched_play.append((hits, cy, cx, name))
                elif (q_lower in name_lower or (q_words and all(w in name_lower for w in q_words))) and e.control_type in (
                    "HyperlinkControl", "ListItemControl", "DataItemControl", "TextControl", "ButtonControl",
                ):
                    query_matches.append((cy, cx, name))

            if matched_play:
                matched_play.sort(key=lambda item: (-item[0], item[1]))
                _, py, px, _ = matched_play[0]
                pyautogui.moveTo(px, py, duration=0.12)
                time.sleep(0.08)
                pyautogui.click(px, py)
                time.sleep(0.8)
                playing, track = _is_spotify_playing(hwnd)
                if playing and _spotify_track_matches(track, search_query):
                    return True, track

            if query_matches:
                query_matches.sort(key=lambda item: item[0])
                my, mx, _ = query_matches[0]
                pyautogui.moveTo(mx, my, duration=0.12)
                time.sleep(0.15)
                pyautogui.doubleClick(mx, my)
                time.sleep(0.85)
                playing, track = _is_spotify_playing(hwnd)
                if playing and _spotify_track_matches(track, search_query):
                    return True, track
                # Clicking a track/artist link may have opened its page with a prominent green Play button in center pane
                after_elems = screen_observer._cached_uia_elements(hwnd, max_elements=180, budget_s=0.7) or ()
                for e in after_elems:
                    cx, cy = e.center
                    if not (c_left < cx < c_right and c_top < cy < c_bottom):
                        continue
                    nm = (e.name or "").strip().lower()
                    if e.control_type == "ButtonControl" and (nm == "play" or (nm.startswith("play ") and _spotify_track_matches(nm, search_query))):
                        pyautogui.click(cx, cy)
                        time.sleep(0.8)
                        playing, track = _is_spotify_playing(hwnd)
                        if playing and _spotify_track_matches(track, search_query):
                            return True, track
                        break
        except Exception as e:
            print(f"[Spotify UIA] Search click warning: {e}")
        # Never fall back to transport Play/Next/Spacebar for a specific search query: that replays or skips the OLD song!
        return False, ""

    # 2. Try clicking the transport bar Play button via UIA or pressing Spacebar inside Spotify
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            for ctrl, _ in auto.WalkControl(root, maxDepth=12):
                if not ctrl.IsOffscreen and ctrl.ControlType == auto.ControlType.ButtonControl:
                    nm = (ctrl.Name or "").strip().lower()
                    if nm == "play" or nm.startswith("play "):
                        r = ctrl.BoundingRectangle
                        if r.width() > 0 and r.height() > 0:
                            cx, cy = int((r.left + r.right) / 2), int((r.top + r.bottom) / 2)
                            pyautogui.click(cx, cy)
                            time.sleep(0.75)
                            playing, track = _is_spotify_playing(hwnd)
                            if playing:
                                return True, track
                            break
    except Exception:
        pass

    # 3. Focus Spotify window and send Spacebar (Spotify's native Play/Pause shortcut)
    _force_foreground_window(hwnd)
    time.sleep(0.15)
    pyautogui.press("space")
    time.sleep(0.75)
    playing, track = _is_spotify_playing(hwnd)
    if playing:
        return True, track

    # 4. Hardware media Play/Pause key fallback
    _send_media_vk(0xB3, times=1)
    time.sleep(0.75)
    return _is_spotify_playing(hwnd)


def _ensure_spotify_window() -> tuple[int | None, bool]:
    """Focuses an existing Spotify window or launches Spotify and waits until its window appears."""
    was_running = _spotify_running()
    hwnd, _ = _find_app_window("spotify")
    if not hwnd:
        os.startfile("spotify:")
        for _ in range(30):
            time.sleep(0.25)
            hwnd, _ = _find_app_window("spotify")
            if hwnd:
                break
        if hwnd:
            time.sleep(0.8 if was_running else 2.6)
    if hwnd:
        _force_foreground_window(hwnd)
        time.sleep(0.2)
    return hwnd, was_running


def _spotify_ui_search(hwnd: int, query: str) -> bool:
    """
    Types `query` directly into Spotify Desktop's search input via UIA or Ctrl+L/Ctrl+K.
    Modern Windows Spotify Desktop silently ignores `spotify:search:` URI launches when already open.
    Returns True if the search input was focused and submitted.
    """
    import pyperclip
    import win32gui

    _force_foreground_window(hwnd)
    time.sleep(0.18)
    win_rect = win32gui.GetWindowRect(hwnd)
    focused_search = False

    # 1. Prefer clicking Spotify's visible search EditControl directly via UIA
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            search_edit = None
            search_nav = None
            for ctrl, _ in auto.WalkControl(root, maxDepth=12):
                if ctrl.IsOffscreen:
                    continue
                r = ctrl.BoundingRectangle
                if r.width() <= 0 or r.height() <= 0:
                    continue
                name_l = (ctrl.Name or "").strip().lower()
                if ctrl.ControlType in (auto.ControlType.EditControl, auto.ControlType.ComboBoxControl):
                    if ("search" in name_l or "what do you want to play" in name_l
                            or r.top < win_rect[1] + 140):
                        search_edit = ctrl
                        break
                elif search_nav is None and ctrl.ControlType in (
                    auto.ControlType.ButtonControl,
                    auto.ControlType.HyperlinkControl,
                    auto.ControlType.TabItemControl,
                ) and name_l in ("search", "search spotify"):
                    search_nav = ctrl

            if search_edit is None and search_nav is not None:
                nr = search_nav.BoundingRectangle
                pyautogui.click(int((nr.left + nr.right) / 2), int((nr.top + nr.bottom) / 2))
                time.sleep(0.3)
                for ctrl, _ in auto.WalkControl(root, maxDepth=12):
                    if not ctrl.IsOffscreen and ctrl.ControlType in (
                        auto.ControlType.EditControl,
                        auto.ControlType.ComboBoxControl,
                    ):
                        r = ctrl.BoundingRectangle
                        if r.width() > 0 and r.height() > 0:
                            search_edit = ctrl
                            break

            if search_edit is not None:
                er = search_edit.BoundingRectangle
                pyautogui.click(int((er.left + er.right) / 2), int((er.top + er.bottom) / 2))
                time.sleep(0.15)
                focused_search = True
    except Exception:
        pass

    # 2. Fallback: Spotify Desktop keyboard shortcut Ctrl+L focuses the top Search input directly.
    #    CEF/Electron windows sometimes expose PaneControl/DocumentControl instead of EditControl
    #    until accessibility hydrates, so accept Ctrl+L whenever Spotify holds foreground focus
    #    and focus isn't stuck on a non-input Button/ListItem (in which case try Ctrl+K).
    if not focused_search and _get_target_app_window() == hwnd:
        pyautogui.hotkey("ctrl", "l")
        time.sleep(0.25)
        focused_search = True
        try:
            import uiautomation as auto
            with auto.UIAutomationInitializerInThread():
                fc = auto.GetFocusedControl()
                if fc and fc.ControlType not in (
                    auto.ControlType.EditControl,
                    auto.ControlType.ComboBoxControl,
                    auto.ControlType.DocumentControl,
                    auto.ControlType.PaneControl,
                    auto.ControlType.WindowControl,
                ):
                    pyautogui.hotkey("ctrl", "k")
                    time.sleep(0.25)
        except Exception:
            pass

    if not focused_search:
        return False

    # 3. Clear any prior search query, paste new query while preserving clipboard, and submit.
    prev_clip = None
    try:
        prev_clip = pyperclip.paste()
    except Exception:
        pass
    try:
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.06)
        pyautogui.press("backspace")
        time.sleep(0.06)
        paste_into_focused(query)
        time.sleep(0.12)
        pyautogui.press("enter")
    finally:
        if prev_clip is not None:
            try:
                if pyperclip.paste() == query:
                    pyperclip.copy(prev_clip)
            except Exception:
                pass
    return True


def search_on_spotify(query: str) -> str:
    """Opens Spotify and types `query` into Spotify's live search bar without triggering stale playback."""
    q = str(query or "").strip(" .,!?")
    if not q:
        return "What would you like me to search for on Spotify?"
    try:
        hwnd, _ = _ensure_spotify_window()
        if not hwnd:
            return f"I couldn't find or open the Spotify window to search for {q}."
        if _spotify_ui_search(hwnd, q):
            return f"Searched Spotify for {q}."
        return f"I brought up Spotify, but I couldn't focus its search bar to search for {q}."
    except Exception as e:
        return f"Spotify search failed: {e}"


def play_on_spotify(query: str = "") -> str:
    """Opens Spotify and plays music. If a song/artist query is given, searches for it in the UI and plays the top match."""
    q = str(query or "").strip(" .,!?")
    generic = (
        "",
        "music",
        "some music",
        "the music",
        "my music",
        "a song",
        "some songs",
        "songs",
        "something",
        "anything",
        "spotify",
        "playback",
    )

    try:
        if q.lower() in generic:
            # Check if Spotify is already playing
            hwnd, _ = _find_app_window("spotify")
            if hwnd:
                already_playing, current_track = _is_spotify_playing(hwnd)
                if already_playing:
                    _force_foreground_window(hwnd)
                    return f"Spotify is already playing {current_track}."

            hwnd, _ = _ensure_spotify_window()
            if not hwnd:
                _send_media_vk(0xB3, times=1)
                return "Launched Spotify and sent play command."

            playing, track = _trigger_spotify_window_play(hwnd, search_query="")
            if playing and track:
                return f"Now playing {track} on Spotify."
            return "Opened Spotify and started playback."

        # Specific song or artist search — use live Spotify UI search (Ctrl+L / UIA EditControl)
        hwnd, _ = _ensure_spotify_window()
        if not hwnd:
            return f"I couldn't open Spotify to play {q}."
        searched = _spotify_ui_search(hwnd, q)
        if not searched:
            return f"I brought up Spotify, but I couldn't focus its search bar to search for {q}."
        time.sleep(1.6)
        playing, track = _trigger_spotify_window_play(hwnd, search_query=q)
        if playing and track:
            return f"Now playing {track} on Spotify."
        if playing:
            return f"Started playing {q} on Spotify."
        return f"I searched Spotify for {q}, though playback didn't start automatically - click the track to play it."
    except Exception as e:
        return f"Spotify control failed: {e}"


AVAILABLE_TOOLS = {
    "now_playing": describe_now_playing,
    "open_application": open_application,
    "close_application": close_application,
    "close_all_windows": close_all_windows,
    "switch_to_app": switch_to_app,
    "find_and_open_file": find_and_open_file,
    "scan_active_ui": scan_active_ui,
    "click_element": click_element,
    "type_into_element": type_into_element,
    "find_and_click_element": find_and_click_element,
    "find_and_type_element": find_and_type_element,
    "click_screen_element": click_screen_element,
    "set_system_volume": set_system_volume,
    "adjust_system_volume": adjust_system_volume,
    "control_media": control_media,
    "play_on_spotify": play_on_spotify,
    "write_into_app": write_into_app,
    "get_system_diagnostics": get_system_diagnostics,
    "get_active_window": get_active_window,
    "minimize_window": minimize_window,
    "maximize_window": maximize_window,
    "scroll_page": scroll_page,
    "type_text": type_text,
    "press_key": press_key,
    "open_folder": open_folder,
    "open_url": open_url,
    "web_search": web_search,
    "create_folder": create_folder,
    "empty_recycle_bin": empty_recycle_bin,
    "lock_screen": lock_screen,
    "save_file": save_file,
    "undo_action": undo_action,
    "redo_action": redo_action,
    "select_all": select_all,
    "copy_text": copy_text,
    "paste_text": paste_text,
    "close_active_tab": close_active_tab,
    "open_new_tab": open_new_tab,
    "get_time": get_time,
    "get_date": get_date,
    "hide_ui": hide_ui,
    "show_ui": show_ui,
    "enter_sleep_mode": enter_sleep_mode,
    "set_reminder": set_reminder,
    "remember_fact": remember_fact,
    "forget_fact": forget_fact,
}

from . import computer as _computer  # noqa: E402
AVAILABLE_TOOLS.update(_computer.TOOLS)
for _name, _fn in _computer.TOOLS.items():
    globals().setdefault(_name, _fn)


# ===========================================================================
# VOICE (TTS): KOKORO-82M CUDA STREAMING & ASYNC PLAYBACK ENGINE
# ===========================================================================

def _normalize_stt_text(text: str) -> str:
    """Normalizes common phonetic Whisper transcriptions for Epsilon and desktop apps."""
    out = text.strip()
    # Normalize phonetic variants of the wake word 'Epsilon'
    out = re.sub(
        r"\b(epselon|upsilon|absalon|exilon|epsilom|epsilons|epstein)\b",
        "Epsilon",
        out,
        flags=re.IGNORECASE,
    )
    # Normalize compound app names often split by STT
    out = re.sub(r"\bnote\s+pad\b", "notepad", out, flags=re.IGNORECASE)
    out = re.sub(r"\bword\s+pad\b", "wordpad", out, flags=re.IGNORECASE)
    out = re.sub(r"\byou\s+tube\b", "youtube", out, flags=re.IGNORECASE)
    out = re.sub(r"\b(spot\s+if\s+i|spot\s+a\s+fly|spotifi)\b", "spotify", out, flags=re.IGNORECASE)
    out = re.sub(r"^(?:right|ride)\s+(a|an|me|some|the)\b", r"write \1", out, flags=re.IGNORECASE)
    return out


WORD_TO_NUM = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "twenty five": 25,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "seventy five": 75, "eighty": 80, "ninety": 90, "hundred": 100, "one hundred": 100,
}

ACTION_CUE_RE = re.compile(
    r"\b(open|launch|start|run|close|quit|exit|kill|switch|focus|bring|pull up|minimize|maximize|"
    r"hide|show|play|pause|resume|stop|skip|next|previous|song|music|track|spotify|volume|louder|"
    r"quieter|softer|mute|unmute|click|press|hit|tap|type|write|draft|compose|jot|paste|copy|save|"
    r"undo|redo|select|scroll|search|google|look up|find|folder|file|notepad|word|chrome|edge|"
    r"calculator|settings|discord|youtube|tab|window|screen|lock|recycle bin|diagnostics|cpu|ram|"
    r"battery|time|date|remind|reminder|remember|forget|document|doc|essay|letter|email|story|poem|"
    r"screenshot|snip|brightness|dark|light|mode|theme|shut\s*down|restart|reboot|sign out|log out|sleep|"
    r"wifi|wi-fi|bluetooth|setting|settings|snap|zoom|refresh|reload|back|forward|desktop|clipboard|"
    r"mouse|delete|rename|move|create|make|new|list|disk|storage|ip|uptime|calculate|translate|maps|"
    r"directions|print|bold|italic|underline|emoji|notifications|kill|force|frozen|monitor|explorer|"
    r"downloads|documents|pictures|excel|powerpoint|paint|terminal|task manager)\b",
    re.IGNORECASE,
)


def _extract_number(text: str, default: float = 50.0) -> float:
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if match:
        return float(match.group())
    words = text.lower().replace('-', ' ').split()
    values = dict(WORD_TO_NUM, thirteen=13, fourteen=14, sixteen=16, seventeen=17,
                  eighteen=18, nineteen=19, sixty=60, seventy=70, eighty=80, ninety=90)
    total = 0
    found = False
    for word in words:
        if word == 'hundred':
            total = max(total, 1) * 100
            found = True
        elif word in values:
            total += values[word]
            found = True
    return float(total) if found else default


def _normalize_command_text(user_text: str) -> str:
    """Strips polite conversational prefixes and suffixes so desktop command patterns match reliably."""
    t = _normalize_stt_text(user_text).strip(" .,?!")
    t = re.sub(
        r"^(?:(?:hey|ok|okay|yo|well|um|uh)\s+)*(?:(?:epsilon|jarvis)[\s,.:;!?-]*)?"
        r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|please\s+|i\s+(?:want|need|would\s+like)\s+(?:you\s+)?to\s+|"
        r"go\s+ahead\s+and\s+|kindly\s+|for\s+me\s+)+",
        "",
        t,
        flags=re.IGNORECASE,
    ).strip(" .,?!")
    t = re.sub(
        r"\s+(?:please|for\s+me|right\s+now|now|thank\s+you|thanks)$",
        "",
        t,
        flags=re.IGNORECASE,
    ).strip(" .,?!")
    return t


CLAUSE_VERBS = (
    r"open|launch|start|run|close|quit|exit|play|pause|resume|search|google|look\s+up|go\s+to|type|press|"
    r"click|set|turn|mute|unmute|minimize|maximize|switch|take|lock|save|scroll|create|make|copy|paste|"
    r"select|undo|redo|snap|zoom|refresh|show|hide|remind|delete|rename|move|empty|write|draft|compose|"
    r"skip|shut\s+down|restart|put|bring|pull\s+up|find|translate|calculate|print"
)
_CLAUSE_SPLIT_RE = re.compile(
    rf"\s*(?:,\s*)?(?:\band\s+then\b|\bthen\b|\band\s+also\b|\bafter\s+that\b|\band\b|,)\s+(?=(?:{CLAUSE_VERBS})\b)",
    re.IGNORECASE,
)
_WRITE_VERBS = r"(?:write|draft|compose|type\s+up|generate|jot\s+down)"


class DesktopRouter:
    def _compose_into(self, app_name: str, request: str) -> str:
        """Generates content with the LLM and writes it into an app (Brain overrides with streaming)."""
        self.tts.enqueue_sentence("On it, writing that now.")
        return write_into_app(app_name, self._generate_text(request))

    def _try_execute_desktop_command(self, user_text: str) -> str | None:
        """Routes single and compound commands deterministically; None means 'not understood'."""
        cleaned = _normalize_command_text(user_text)
        if not cleaned:
            return None
        # "open X and write Y" must be handled whole: Y may itself contain "and".
        result = self._route_compose(cleaned)
        if result is not None:
            return result
        clauses = [c.strip(" .,!?") for c in _CLAUSE_SPLIT_RE.split(cleaned) if c.strip(" .,!?")]
        if len(clauses) <= 1:
            return self._route_single(cleaned)
        # Every clause must be understood; otherwise let the LLM planner handle the whole request.
        results = []
        for index, clause in enumerate(clauses):
            result = self._route_compose(clause, follows_open=index > 0) or self._route_single(clause)
            if result is None:
                return None if not results else " ".join(results + [f"I didn't understand: {clause}."])
            results.append(str(result))
            time.sleep(0.35)  # let the previous window settle before acting on it
        return " ".join(results)

    def _route_compose(self, cleaned: str, follows_open: bool = False) -> str | None:
        """Handles every 'write/draft an essay (in X)' style request."""
        app_words = r"(notepad|word|microsoft\s+word|ms\s+word|text\s+editor|(?:a\s+|new\s+|blank\s+|word\s+)*(?:document|doc)|wordpad|[a-z0-9 ]{2,30}?)"
        # 1. "open <app> and write <request>"
        m = re.match(
            rf"^(?:open|launch|start|switch\s+to|create|make|start)\s+(?:up\s+)?(?:the\s+|my\s+|this\s+|a\s+|an\s+)?{app_words}"
            rf"\s+(?:and\s+)?(?:then\s+)?(?:please\s+)?{_WRITE_VERBS}\s+(?:me\s+)?(.+?)"
            r"(?:\s+(?:in|into|on|inside)\s+(?:it|there|this|that))?$",
            cleaned, re.IGNORECASE)
        if m:
            return self._compose_into(m.group(1).strip(), m.group(2).strip())
        # 2. "in this notepad write a short story"
        m = re.match(
            r"^(?:in|into|on|inside)\s+(?:the\s+|this\s+|my\s+|a\s+)?(notepad|word|microsoft\s+word|document|window|app|text\s+editor)"
            rf"[\s,:-]+(?:please\s+)?{_WRITE_VERBS}\s+(?:me\s+)?(.+)$",
            cleaned, re.IGNORECASE)
        if m:
            return self._compose_into(m.group(1).strip(), m.group(2).strip())
        # 3. "write an essay about X in word" / "write a poem here"
        m = re.match(
            rf"^{_WRITE_VERBS}\s+(?:me\s+)?(.+?)\s+(?:in|into|on|inside|to|using)\s+(?:the\s+|this\s+|my\s+|a\s+|an\s+|new\s+)?"
            r"(notepad|word|microsoft\s+word|(?:word\s+|new\s+|blank\s+)?(?:document|doc)|text\s+editor|wordpad|it|here|there|this|that)$",
            cleaned, re.IGNORECASE)
        if m:
            return self._compose_into(m.group(2).strip(), m.group(1).strip())
        m = re.match(rf"^{_WRITE_VERBS}\s+(?:me\s+)?(.+?)\s+(here|there)$", cleaned, re.IGNORECASE)
        if m:
            return self._compose_into("here", m.group(1).strip())
        # 4. Bare "write an essay about X" -> a fresh document (or the just-opened app in a compound).
        m = re.match(
            rf"^(?:{_WRITE_VERBS}|make|create)\s+(?:me\s+|up\s+)?((?:a|an|the|some|my)\s+(?:\w+\s+){{0,3}}?"
            r"(?:story|poem|essay|email|e-mail|letter|paragraph|note|notes|list|article|script|report|summary|"
            r"speech|outline|cover\s+letter|resume|blog\s+post|post|message|review|song|lyrics|haiku|draft|plan|"
            r"recipe|description|proposal|memo|agenda|document|doc|introduction|conclusion|joke|limerick|rap|"
            r"thank\s+you\s+note|bio|biography|paper|homework|assignment|answer|response|code|program|function).*)$",
            cleaned, re.IGNORECASE)
        if m:
            if re.fullmatch(r"(?:(?:a|an|the|my|new|blank|empty|word)\s+)*(?:document|doc)", m.group(1).strip(), re.IGNORECASE):
                return open_application("document")
            return self._compose_into("here" if follows_open else "document", m.group(1).strip())
        return None

    def _route_single(self, user_text: str) -> str | None:
        """
        Layer 1: Fast, deterministic computer-use & desktop action router for one clause.
        """
        cleaned = _normalize_command_text(user_text)
        if not cleaned:
            return None
        lower = cleaned.lower()

        # -------------------------------------------------------------------
        # 0. SPOTIFY COMMANDS
        # -------------------------------------------------------------------

        # 0e. Spotify commands (including "open spotify and play...", "play the music on spotify", "play <song> on spotify")
        if "spotify" in lower:
            if re.search(r"\b(pause|stop)\b", lower):
                return control_media("playpause")
            if re.search(r"\b(next|skip)\b", lower):
                return control_media("nexttrack")
            if re.search(r"\b(previous|prev|last|back)\b", lower):
                return control_media("prevtrack")
            if re.search(r"\b(close|quit|exit)\b", lower):
                return close_application("spotify")
            if re.search(r"\b(play|put\s+on|start|resume|listen\s+to)\b", lower):
                m_q = re.search(r"\b(?:play|put\s+on|start|resume|listen\s+to)\s+(.+)$", lower)
                query = m_q.group(1) if m_q else ""
                query = re.sub(
                    r"\b(?:on|in|using|with|from)\s+spotify\b|\bspotify\b|^(?:the|some|my|a)\s+",
                    "",
                    query,
                ).strip(" .,!?")
                return play_on_spotify(query)

        # -------------------------------------------------------------------
        # 1. TIME, DATE & DIAGNOSTICS
        # -------------------------------------------------------------------
        if re.search(r"\b(what\s+time\s+is\s+it|current\s+time|tell\s+me\s+the\s+time|what's\s+the\s+time|time\s+is\s+it)\b", lower):
            return get_time()
        if re.search(r"\b(what\s+date\s+is\s+it|what's\s+the\s+date|what\s+day\s+is\s+it|today's\s+date)\b", lower):
            return get_date()
        if re.search(r"\b(diagnostics|system\s+status|cpu\s+usage|ram\s+usage|memory\s+usage|system\s+health|battery\s+level)\b", lower):
            return get_system_diagnostics()

        # -------------------------------------------------------------------
        # 2. WINDOW, TAB & SHORTCUT MANAGEMENT
        # -------------------------------------------------------------------
        if re.search(r"\b(open\s+a?\s*new\s+tab|new\s+tab)\b", lower):
            return open_new_tab()
        if re.search(r"\b(close\s+(the\s+|this\s+)?(active\s+|current\s+)?tab)\b", lower):
            return close_active_tab()
        if re.search(r"\b(minimize\s+all|close\s+all\s+windows|show\s+desktop)\b", lower):
            return close_all_windows()
        if re.search(r"\b(minimize\s+(the\s+|this\s+)?window|minimize\s+this|minimize\s+it)\b", lower):
            return minimize_window()
        if re.search(r"\b(maximize\s+(the\s+|this\s+)?window|maximize\s+this|maximize\s+it|full\s+screen)\b", lower):
            return maximize_window()
        if re.search(r"\b(what\s+window\s+is\s+(active|open)|active\s+window)\b", lower):
            return f"Active window is {get_active_window()}."

        if lower in ("save", "save file", "save document", "save this", "save it"):
            return save_file()
        if lower in ("undo", "undo that", "undo last action"):
            return undo_action()
        if lower in ("redo", "redo that"):
            return redo_action()
        if lower in ("select all", "highlight all"):
            return select_all()
        if lower in ("copy", "copy that", "copy selection", "copy text", "copy this"):
            return copy_text()
        if lower in ("paste", "paste that", "paste clipboard", "paste text", "paste here", "paste it"):
            return paste_text()
        if "empty recycle bin" in lower or "clear recycle bin" in lower:
            return empty_recycle_bin()
        if lower in ("lock screen", "lock pc", "lock computer", "lock workstation", "lock my pc"):
            return lock_screen()

        # -------------------------------------------------------------------
        # 3. VOLUME & MEDIA CONTROL
        # -------------------------------------------------------------------
        if re.search(r"\b(set\s+(?:the\s+)?volume|volume\s+to|change\s+(?:the\s+)?volume|volume\s+at)\b", lower):
            lvl = int(_extract_number(lower, 50))
            return set_system_volume(lvl)
        if re.search(r"\b(volume\s+up|turn\s+(?:it|the\s+volume)\s+up|turn\s+up\s+(?:the\s+)?volume|louder|make\s+it\s+louder|increase\s+(?:the\s+)?volume|raise\s+(?:the\s+)?volume)\b", lower):
            return adjust_system_volume(14)
        if re.search(r"\b(volume\s+down|turn\s+(?:it|the\s+volume)\s+down|turn\s+down\s+(?:the\s+)?volume|quieter|softer|make\s+it\s+quieter|decrease\s+(?:the\s+)?volume|lower\s+(?:the\s+)?volume)\b", lower):
            return adjust_system_volume(-14)
        if re.search(r"\b(mute|unmute|toggle\s+mute|mute\s+audio|mute\s+volume)\b", lower):
            return control_media("volumemute")

        if re.search(r"\b(next\s+track|next\s+song|skip\s+song|skip\s+track|skip\s+this\s+song)\b", lower):
            return control_media("nexttrack")
        if re.search(r"\b(previous\s+track|previous\s+song|last\s+song|go\s+back\s+a\s+song)\b", lower):
            return control_media("prevtrack")
        if re.search(r"\b(pause\s+(?:the\s+)?(?:music|song|video|playback|media)|stop\s+(?:the\s+)?(?:music|song|playing|playback)|pause\s+it|unpause|play\s+pause|toggle\s+media|play\s+video)\b", lower) or lower == "pause":
            return control_media("playpause")

        # Generic music playback ("play music", "play the music", "play some music", "resume the music", "play a song")
        if re.search(r"^(?:play|start|resume|put\s+on)\s+(?:the\s+|some\s+|my\s+|a\s+)?(?:music|song|songs|tracks|playback)$", lower) or lower in ("play music", "resume music", "resume"):
            return play_on_spotify("")

        # Specific song playback ("play <song name>")
        m_play_song = re.match(r"^(?:play|put\s+on)\s+(?!a\s+game|with\b|around\b)(.+)$", cleaned, re.IGNORECASE)
        if m_play_song:
            song_q = m_play_song.group(1).strip(" .,!?")
            if song_q:
                return play_on_spotify(song_q)

        # -------------------------------------------------------------------
        # 3b. SYSTEM, POWER, DISPLAY, WINDOWS & EXTENDED TOOLS
        # -------------------------------------------------------------------
        from . import computer as pc
        if re.search(r"\b(cancel|abort|stop)\s+(the\s+)?(shutdown|restart|reboot)\b", lower):
            return pc.cancel_shutdown()
        if re.search(r"^(shut\s*down|power\s+off|turn\s+off)\s+(the\s+|my\s+)?(pc|computer|laptop|system)?$", lower):
            return pc.shutdown_computer()
        if re.search(r"^(restart|reboot)\s*(the\s+|my\s+)?(pc|computer|laptop|system)?$", lower):
            return pc.restart_computer()
        if re.search(r"^(sign|log)\s+(me\s+)?out$", lower):
            return pc.sign_out()
        if re.search(r"^(put\s+(the\s+)?(pc|computer)\s+to\s+sleep|sleep\s+(the\s+)?(pc|computer))$", lower):
            return pc.sleep_computer()
        if re.search(r"\b(take\s+a\s+)?(screenshot|screen\s+shot|screen\s+capture)\b", lower) and "settings" not in lower:
            if re.search(r"\b(part|area|region|portion|snip)\b", lower):
                return pc.snip_screen()
            return pc.take_screenshot()
        if re.search(r"\bsnip(ping)?\b", lower) and "tool" not in lower:
            return pc.snip_screen()
        m = re.search(r"\b(?:turn\s+on|enable|switch\s+to|use|go)\s+(dark|light)\s+(?:mode|theme)\b|^(dark|light)\s+(?:mode|theme)$", lower)
        if m:
            return pc.set_dark_mode((m.group(1) or m.group(2)) == "dark")
        m = re.search(r"\b(?:turn\s+off|disable)\s+(dark|light)\s+(?:mode|theme)\b", lower)
        if m:
            return pc.set_dark_mode(m.group(1) == "light")
        if re.search(r"\bbrightness\b", lower):
            if re.search(r"\d|\b(to|at)\b", lower):
                return pc.set_brightness(_extract_number(lower, 50))
            if re.search(r"\b(up|increase|raise|higher|brighter)\b", lower):
                return pc.set_brightness(80)
            if re.search(r"\b(down|decrease|lower|dim|darker)\b", lower):
                return pc.set_brightness(30)
        m = re.match(r"^(?:open|show|go\s+to|pull\s+up)\s+(?:the\s+|my\s+)?(.+?)\s+settings?$", lower)
        if m:
            return pc.open_settings_page(m.group(1))
        m = re.search(r"\b(?:turn\s+(?:on|off)|toggle|enable|disable|connect\s+to)\s+(?:the\s+)?(wi-?fi|bluetooth|airplane\s+mode|hotspot|night\s+light|vpn|do\s+not\s+disturb)\b", lower)
        if m:
            return pc.open_settings_page(m.group(1)) + " Windows needs you to flip that switch yourself."
        m = re.search(r"\bsnap\s+(?:the\s+|this\s+)?(?:window\s+)?(?:to\s+the\s+)?(left|right)\b|\bmove\s+(?:the\s+|this\s+)?window\s+(?:to\s+the\s+)?(left|right)\b", lower)
        if m:
            return pc.snap_window(m.group(1) or m.group(2))
        if re.search(r"\b(other|next|second)\s+(monitor|screen|display)\b", lower):
            return pc.move_window_to_other_monitor()
        if re.search(r"\b(new|create\s+a?\s*(new\s+)?)\s*virtual\s+desktop\b|^new\s+desktop$", lower):
            return pc.new_virtual_desktop()
        m = re.search(r"\b(?:switch\s+to\s+|go\s+to\s+)?(?:the\s+)?(next|previous|left|right)\s+(?:virtual\s+)?desktop\b", lower)
        if m:
            return pc.switch_virtual_desktop(m.group(1))
        if re.search(r"\bclose\s+(this\s+|the\s+)?(virtual\s+)?desktop\b", lower):
            return pc.close_virtual_desktop()
        if re.search(r"^(alt\s+tab|switch\s+windows?|previous\s+window|last\s+window)$", lower):
            return pc.switch_window()
        if re.search(r"\b(what|which)\s+(windows|apps|programs)\s+(are\s+)?(open|running)\b|\blist\s+(open\s+)?(windows|apps|running\s+apps)\b", lower):
            return pc.list_open_windows()
        m = re.match(r"^(?:open|show)\s+(?:the\s+)?(start(?:\s+menu)?|task\s+view|notifications?|notification\s+center|action\s+center|quick\s+settings|clipboard\s+history|emoji(?:\s+panel|\s+picker)?|run(?:\s+dialog)?|widgets|game\s+bar|magnifier)$", lower)
        if m:
            panel = m.group(1).replace("action center", "quick settings").replace("notification center", "notifications")
            return pc.open_shell_panel(re.sub(r"\s+(menu|panel|picker|dialog)$", "", panel).replace("notification", "notifications").replace("notificationss", "notifications"))
        if re.search(r"^(start\s+)?(voice\s+typing|dictation|dictate)$", lower):
            return pc.open_shell_panel("voice typing")
        m = re.search(r"\bzoom\s+(in|out)\b|\b(reset)\s+(?:the\s+)?zoom\b", lower)
        if m:
            return pc.zoom(m.group(1) or "reset")
        if re.search(r"^(refresh|reload)(\s+(the\s+|this\s+)?(page|tab|window|it))?$", lower):
            return pc.refresh_page()
        if re.search(r"^(go\s+back|back|previous\s+page)$", lower):
            return pc.go_back()
        if re.search(r"^(go\s+forward|forward|next\s+page)$", lower):
            return pc.go_forward()
        if re.search(r"\b(reopen|restore)\s+(the\s+)?(last\s+)?(closed\s+)?tab\b", lower):
            return pc.reopen_closed_tab()
        if re.search(r"^(next|switch)\s+tab$", lower):
            return pc.next_tab()
        if re.search(r"^(previous|last)\s+tab$", lower):
            return pc.previous_tab()
        if re.search(r"^(open\s+)?(a\s+)?new\s+window$", lower):
            return pc.new_window()
        m = re.match(r"^(?:find|search\s+for)\s+(.+?)\s+(?:on|in)\s+(?:this|the)\s+(?:page|document|file)$", cleaned, re.IGNORECASE)
        if m:
            return pc.find_on_page(m.group(1))
        if re.search(r"^print(\s+(this|it|the\s+(page|document|file)))?$", lower):
            return pc.print_document()
        m = re.match(r"^(?:make\s+(?:it|this|that|the\s+text|the\s+selection)\s+|toggle\s+)?(bold|italic|italics|underline|underlined|strikethrough)$", lower)
        if m:
            return pc.format_text(m.group(1).replace("italics", "italic").replace("underlined", "underline"))
        m = re.match(r"^(?:new\s+line|new\s+paragraph|next\s+line|press\s+enter)(?:\s+(.+?)\s+times)?$", lower)
        if m and lower not in ("press enter",):
            return pc.new_line(int(_extract_number(m.group(1) or "1", 1)) * (2 if "paragraph" in lower else 1))
        m = re.match(r"^(?:delete|remove|erase)\s+(?:the\s+)?(?:last\s+)?(\w+\s+)?words?$", lower)
        if m:
            return pc.delete_last_words(int(_extract_number(m.group(1) or "1", 1)))
        m = re.match(r"^save\s+(?:it|this|the\s+(?:file|document))?\s*as\s+(.+)$", cleaned, re.IGNORECASE)
        if m:
            return pc.save_file_as(m.group(1).strip(" .,!?\"'"))
        if re.search(r"^(right\s+click|double\s+click|left\s+click)$", lower):
            return pc.mouse_click("right" if "right" in lower else "left", double="double" in lower)
        if re.search(r"\b(what'?s|what\s+is|read)\s+(on\s+)?(in\s+)?(my\s+|the\s+)?clipboard\b", lower):
            return pc.get_clipboard()
        if re.search(r"\b(read|what\s+is|what'?s)\s+(the\s+|this\s+)?(selected|highlighted)\s+text\b|\bread\s+(the\s+)?selection\b", lower):
            return pc.read_selected_text()
        if re.search(r"\b(battery)\b", lower) and not re.search(r"settings|saver", lower):
            return pc.get_battery_status()
        if re.search(r"\b(disk|drive|storage)\s+(space|usage|left|free)\b|\bhow\s+much\s+(disk\s+|storage\s+)?space\b", lower):
            return pc.get_disk_space()
        if re.search(r"\b(my\s+)?ip\s+address\b|\bwhat'?s\s+my\s+ip\b", lower):
            return pc.get_ip_address()
        if re.search(r"\buptime\b|\bhow\s+long\s+has\s+(the\s+|my\s+)?(pc|computer)\s+been\s+(on|running)\b", lower):
            return pc.get_uptime()
        m = re.match(r"^(?:calculate|compute|what\s+is|what's)\s+([\d\s.+\-*/x^()%]+(?:\s*(?:plus|minus|times|divided\s+by|multiplied\s+by|over|to\s+the\s+power\s+of)\s*[\d.()]+)*)$", lower)
        if m and re.search(r"\d", m.group(1)) and re.search(r"[+\-*/x^%]|plus|minus|times|divided|multiplied|over|power", m.group(1)):
            return pc.calculate(m.group(1))
        m = re.match(r"^(?:search\s+youtube\s+for|youtube\s+search|play|find|search\s+for|look\s+up)\s+(.+?)\s+(?:on|in)\s+youtube$|^search\s+youtube\s+for\s+(.+)$", cleaned, re.IGNORECASE)
        if m:
            return pc.youtube_search((m.group(1) or m.group(2)).strip())
        m = re.match(r"^(?:directions\s+to|navigate\s+to|show\s+me\s+(?:a\s+)?map\s+of|where\s+is|find)\s+(.+?)(?:\s+on\s+(?:the\s+)?maps?)?$", cleaned, re.IGNORECASE)
        if m and (lower.startswith(("directions", "navigate", "show me")) or re.search(r"\bmaps?$", lower)):
            return pc.open_maps(m.group(1))
        m = re.match(r"^translate\s+(.+?)\s+(?:in)?to\s+(\w+)$", cleaned, re.IGNORECASE)
        if m:
            return pc.translate_text(m.group(1).strip(" '\""), m.group(2))
        m = re.match(r"^(?:force\s+(?:quit|close|kill)|kill)\s+(?:the\s+)?(.+?)(?:\s+process)?$", lower)
        if m:
            return pc.force_quit_app(m.group(1))
        m = re.match(r"^(?:delete|trash|remove)\s+(?:the\s+)?(?:file|folder)\s+(?:called\s+|named\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m:
            return pc.delete_file(m.group(1).strip(" .,!?\"'"))
        m = re.match(r"^rename\s+(?:the\s+)?(?:file\s+|folder\s+)?(.+?)\s+to\s+(.+)$", cleaned, re.IGNORECASE)
        if m:
            return pc.rename_file(m.group(1).strip(" \"'"), m.group(2).strip(" .,!?\"'"))
        m = re.match(r"^move\s+(?:the\s+)?(?:file\s+|folder\s+)?(.+?)\s+to\s+(?:my\s+|the\s+)?(.+?)(?:\s+folder)?$", cleaned, re.IGNORECASE)
        if m and "window" not in lower and "monitor" not in lower:
            return pc.move_file(m.group(1).strip(" \"'"), m.group(2).strip(" .,!?\"'"))
        m = re.match(r"^(?:create|make)\s+(?:a\s+)?(?:new\s+)?(?:text\s+)?file\s+(?:called\s+|named\s+)?(.+?)(?:\s+(?:on|in)\s+(?:my\s+|the\s+)?(desktop|documents|downloads))?$", cleaned, re.IGNORECASE)
        if m:
            return pc.create_text_file(m.group(1).strip(" .,!?\"'"), "", m.group(2) or "desktop")
        m = re.match(r"^(?:what'?s\s+in|list|show\s+me\s+what'?s\s+in|list\s+the\s+files\s+in)\s+(?:my\s+|the\s+)?(desktop|documents|downloads|pictures|music|videos)(?:\s+folder)?$", lower)
        if m:
            return pc.list_folder(m.group(1))

        # -------------------------------------------------------------------
        # 4. SCROLLING & UI AUTOMATION (SCAN, CLICK, TYPE, PRESS)
        # -------------------------------------------------------------------
        if re.search(r"\bscroll\s+(up|down)\b", lower):
            direction = "up" if "up" in lower else "down"
            dist = "page" if "page" in lower else ("all_the_way" if "all the way" in lower else "medium")
            return scroll_page(direction=direction, distance=dist)

        if re.search(r"\b(scan\s+(the\s+)?(active\s+)?(ui|screen|window)|what\s+elements\s+are\s+on\s+screen)\b", lower):
            return scan_active_ui()

        m_type_into = re.match(r"^(?:find\s+and\s+)?type\s+(.+?)\s+(?:into|in)\s+(?:the\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_type_into:
            typed_val = m_type_into.group(1).strip(" '\",.!?")
            target_desc = m_type_into.group(2).strip(" '\",.!?")
            if target_desc.lower() in ("notepad", "this notepad", "word", "this window", "here"):
                return write_into_app(target_desc, typed_val)
            return find_and_type_element(target_desc, typed_val, submit=True)

        m_click = re.match(r"^(?:find\s+and\s+)?(?:click|hit|tap|press\s+on)\s+(?:on\s+)?(?:the\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_click:
            target_desc = re.sub(r"\s+button$", "", m_click.group(1).strip(" '\",.!?"), flags=re.IGNORECASE)
            if target_desc.isdigit():
                return click_element(target_desc)
            return find_and_click_element(target_desc)

        m_type_raw = re.match(r"^type\s+(.+)$", cleaned, re.IGNORECASE)
        if m_type_raw:
            return type_text(m_type_raw.group(1).strip(" '\""))

        m_press = re.match(r"^press\s+(?:the\s+)?(?:key\s+)?(.+?)(?:\s+key)?$", lower)
        if m_press:
            return press_key(m_press.group(1).strip(" .,!?"))

        # -------------------------------------------------------------------
        # 5. WEB SEARCH, URLS, FOLDERS, FILES & APPLICATIONS
        # -------------------------------------------------------------------
        m_open_search = re.match(
            r"^(?:open\s+(?:chrome|google\s+chrome|edge|browser)\s+and\s+)?(?:search\s+(?:the\s+web\s+|google\s+)?for|google|look\s+up|search\s+for)\s+(.+)$",
            cleaned,
            re.IGNORECASE,
        )
        if m_open_search:
            return web_search(m_open_search.group(1).strip(" .,!?"))

        m_url = re.match(r"^(?:open|go\s+to)\s+(?:website\s+|url\s+)?([a-z0-9.-]+\.(?:com|org|net|io|edu|gov)\S*)$", lower)
        if m_url:
            return open_url(m_url.group(1))

        m_create_folder = re.match(r"^(?:create|make)\s+(?:a\s+)?(?:new\s+)?folder\s+(?:called\s+|named\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_create_folder:
            return create_folder(m_create_folder.group(1).strip(" .,!?"))

        m_open_folder = re.match(r"^(?:open|show|pull\s+up)\s+(?:my\s+|the\s+)?(documents|downloads|desktop|pictures|music|videos)(?:\s+folder)?$", lower)
        if m_open_folder:
            return open_folder(m_open_folder.group(1))

        m_open_file = re.match(r"^(?:find\s+and\s+open|open\s+file|find\s+file)\s+(.+)$", cleaned, re.IGNORECASE)
        if m_open_file:
            return find_and_open_file(m_open_file.group(1).strip(" .,!?"))

        m_switch = re.match(r"^(?:switch\s+to|bring\s+up|pull\s+up|focus\s+on?)\s+(.+)$", cleaned, re.IGNORECASE)
        if m_switch:
            return switch_to_app(m_switch.group(1).strip(" .,!?"))

        m_close = re.match(r"^(?:close|exit|quit|kill)\s+(?:the\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_close:
            return close_application(m_close.group(1).strip(" .,!?"))

        m_open = re.match(r"^(?:open|launch|start|run)\s+(?:the\s+|my\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_open:
            return open_application(m_open.group(1).strip(" .,!?"))

        # -------------------------------------------------------------------
        # 6. MEMORY & REMINDERS
        # -------------------------------------------------------------------
        m_remind = re.match(r"^(?:remind\s+me\s+to|set\s+a\s+reminder\s+to)\s+(.+?)\s+in\s+(.+?)\s+minutes?$", cleaned, re.IGNORECASE)
        if m_remind:
            task_text = m_remind.group(1).strip()
            mins = _extract_number(m_remind.group(2), 5.0)
            return set_reminder(task_text, mins)

        m_rem = re.match(r"^remember\s+(?:that\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_rem:
            return remember_fact(m_rem.group(1).strip(" .,!?"))

        m_forget = re.match(r"^forget\s+(?:that\s+|about\s+)?(.+)$", cleaned, re.IGNORECASE)
        if m_forget:
            return forget_fact(m_forget.group(1).strip(" .,!?"))

        return None