"""PC routines (Phase 12): named multi-step modes from epsilon.json, run awake or from standby.

    "routines": {
      "gaming mode": {"say": "Gaming mode, sir.", "steps": [{"close": "discord"}, {"open": "steam"},
                      {"volume": 60}, {"quiet": true}, {"timer": {"minutes": 90, "label": "break"}}]},
      "bedtime": {"steps": [{"media": "pause"}, {"volume": 15}, {"alarm": {"at": "7:00 am"}}, {"lock": true}]}
    }

Every step is one key from STEPS and maps onto an existing tool. Nothing destructive is offered: apps are asked to
close the normal way (no force quit), and there is no shutdown, delete or send step, so routines never need the
spoken confirmation that those actions require. Light module: no heavy imports at module level.
"""
import re
import time

from .storage import read_json, write_json

# step key -> description (for README / --setup); values are checked by validate()
STEPS = {
    "open": "open an app by name",
    "close": "ask an app to close (never force-quit)",
    "volume": "set the PC volume, 0-100",
    "brightness": "set screen brightness, 0-100",
    "media": "play, pause, next or previous",
    "spotify": "play a song, artist or playlist on Spotify",
    "dark_mode": "true or false",
    "settings": "open a Windows Settings page (focus, display, sound...)",
    "timer": "{\"minutes\": 50, \"label\": \"study\"}",
    "alarm": "{\"at\": \"7:00 am\", \"label\": \"\"}",
    "quiet": "true / false / minutes: no unprompted speech (offers, suggestions, announcements)",
    "wait": "seconds to pause between steps, up to 10",
    "lock": "true: lock the PC (last step)",
}
MAX_STEPS = 20
_NAME = re.compile(r"[a-z0-9][a-z0-9 '-]{0,38}[a-z0-9]|[a-z0-9]")


def _text(value, limit=80):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit


def _level(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100


def _step_error(key, value):
    if key in ("open", "close", "spotify", "settings"):
        return None if _text(value) else "needs a short text value"
    if key in ("volume", "brightness"):
        return None if _level(value) else "needs a number from 0 to 100"
    if key == "media":
        return None if value in ("play", "pause", "next", "previous") else "must be play, pause, next or previous"
    if key in ("dark_mode", "lock"):
        return None if isinstance(value, bool) else "must be true or false"
    if key == "quiet":
        ok = isinstance(value, bool) or (isinstance(value, (int, float)) and 0 < value <= 1440)
        return None if ok else "must be true, false or minutes (up to 1440)"
    if key == "wait":
        return None if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 10 \
            else "must be 0-10 seconds"
    if key == "timer":
        ok = isinstance(value, dict) and set(value) <= {"minutes", "label"} and isinstance(
            value.get("minutes"), (int, float)) and 0 < value["minutes"] <= 1440 and str(value.get("label", "")) \
            == value.get("label", "")
        return None if ok else 'must be {"minutes": 1-1440, "label": "..."}'
    if key == "alarm":
        ok = isinstance(value, dict) and set(value) <= {"at", "label"} and _text(value.get("at"), 40)
        return None if ok else 'must be {"at": "7:00 am", "label": "..."}'
    return "is not a routine step"


def validate(routines):
    """epsilon.json 'routines' -> {name: {"say", "steps"}} with lower-case names; ValueError explains a problem."""
    if not isinstance(routines, dict):
        raise ValueError("routines must be an object of name -> {\"steps\": [...]}")
    clean = {}
    for name, routine in routines.items():
        key = " ".join(str(name).lower().split())
        if not _NAME.fullmatch(key):
            raise ValueError(f"routine name {name!r}: use 1-40 letters, digits, spaces, ' or -")
        if not isinstance(routine, dict) or set(routine) - {"say", "steps"} or not isinstance(routine.get("steps"), list):
            raise ValueError(f"routine {name!r} needs \"steps\": [...] (and optionally \"say\")")
        if not 0 < len(routine["steps"]) <= MAX_STEPS:
            raise ValueError(f"routine {name!r} needs 1-{MAX_STEPS} steps")
        if "say" in routine and not _text(routine["say"], 160):
            raise ValueError(f"routine {name!r}: \"say\" must be a short sentence")
        for index, step in enumerate(routine["steps"], 1):
            if not isinstance(step, dict) or len(step) != 1:
                raise ValueError(f"routine {name!r} step {index}: one key per step, e.g. {{\"open\": \"spotify\"}}")
            (kind, value), = step.items()
            problem = _step_error(kind, value)
            if problem:
                raise ValueError(f"routine {name!r} step {index} ({kind}): {problem}")
        lock = [i for i, step in enumerate(routine["steps"]) if step.get("lock")]
        if lock and lock[-1] != len(routine["steps"]) - 1:
            raise ValueError(f"routine {name!r}: lock must be the last step")
        clean[key] = {"say": routine.get("say", ""), "steps": routine["steps"]}
    return clean


def _core(name):
    return re.sub(r"\s+(?:mode|routine)$", "", name)


def find(text, routines):
    """'start gaming mode' / 'gaming mode on' / 'bedtime routine please' -> 'gaming mode'; None otherwise."""
    if not routines:
        return None
    said = " ".join(re.sub(r"[^\w\s'-]", " ", str(text or "").lower()).split())
    said = re.sub(r"^(?:(?:hey|ok|okay|please|epsilon|jarvis|can you|could you|now|let s|lets|let's)\s+)*", "", said)
    said = re.sub(r"^(?:start|run|activate|begin|enter|switch to|go into|go to|turn on|engage|do|it s|its|it's|"
                  r"time for|put me in|put me into)"
                  r"\s+(?:the |my )?", "", said)
    said = re.sub(r"\s+(?:on|please|now|sir|time)$", "", said)
    said = _core(re.sub(r"\s+(?:mode|routine)\s+(?:on|please|now)$", "", said))
    for name in routines:
        if said == _core(name):
            return name
    return None


# --------------------------------------------------------------------------------------- quiet ("do not disturb")
def _quiet_path():
    from .core import ROOT
    return ROOT / "proactive_state.json"


def set_quiet(value, path=None):
    """quiet step: True = until turned off, a number = that many minutes, False = speak freely again."""
    path = path or _quiet_path()
    data = read_json(path, {}) if path.exists() else {}
    if value is False:
        data.pop("quiet_until", None)
    else:
        data["quiet_until"] = time.time() + (float(value) * 60 if not isinstance(value, bool) else 10 * 365 * 86400)
    write_json(path, data)


def quiet_active(path=None):
    """True while a routine has asked Epsilon to keep unprompted speech to itself."""
    try:
        data = read_json(path or _quiet_path(), {})
        return float(data.get("quiet_until", 0)) > time.time()
    except (OSError, ValueError, TypeError, AttributeError):
        return False


# ------------------------------------------------------------------------------------------------ running one
def run(routine, reminders=None, cancelled=lambda: False):
    """Run the steps in order; a failing step is reported and the rest still run (except lock, which only follows
    a clean run). Returns [{"step", "ok", "message"}]."""
    from . import computer, desktop
    results = []
    for step in routine["steps"]:
        if cancelled():
            break
        (kind, value), = step.items()
        try:
            if kind == "open":
                message = desktop.open_application(value)
            elif kind == "close":
                message = desktop.close_application(value)
            elif kind == "volume":
                message = desktop.set_system_volume(int(value))
            elif kind == "brightness":
                message = computer.set_brightness(int(value))
            elif kind == "media":
                message = desktop.control_media({"play": "play", "pause": "pause", "next": "nexttrack",
                                                 "previous": "prevtrack"}[value])
            elif kind == "spotify":
                message = desktop.play_on_spotify(value)
            elif kind == "dark_mode":
                message = computer.set_dark_mode(bool(value))
            elif kind == "settings":
                message = computer.open_settings_page(value)
            elif kind == "timer":
                message = reminders.set_timer(value["minutes"], value.get("label", "")) if reminders else "No timers."
            elif kind == "alarm":
                message = reminders.set_alarm(value["at"], value.get("label", "")) if reminders else "No alarms."
            elif kind == "quiet":
                set_quiet(value)
                message = "Quiet mode on." if value is not False else "Quiet mode off."
            elif kind == "wait":
                time.sleep(float(value))
                message = f"Waited {value} s."
            elif kind == "lock":
                if not value:
                    continue
                if any(not r["ok"] for r in results):
                    message = "Not locking: an earlier step failed."
                else:
                    message = desktop.lock_screen()
            else:
                message = "Unknown step."
            ok = not re.search(r"\b(?:error|failed|couldn't|could not|not found|unknown|no timers|no alarms|"
                               r"not locking)\b", str(message), re.I)
        except Exception as exc:
            message, ok = type(exc).__name__, False
        results.append({"step": kind, "ok": ok, "message": str(message)[:160]})
    return results


def summary(name, routine, results):
    """What Epsilon says afterwards: the routine's own line, plus any step that didn't work."""
    failed = [r["step"] for r in results if not r["ok"]]  # step names only: tool messages stay in the log
    said = routine.get("say") or f"{name[0].upper() + name[1:]} is set, sir."
    if failed:
        said += f" The {', '.join(dict.fromkeys(failed))} step{'s' * (len(failed) > 1)} didn't work, though."
    return said
