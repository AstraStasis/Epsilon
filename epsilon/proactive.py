"""Proactive behaviour: Epsilon speaks before being asked.

- Briefing: the first wake of the day, or the first wake after the user was away 2+ hours (no keyboard or
  mouse input, which also covers a locked PC). A deterministic template - no language model, so nothing is
  invented: greeting, time, weather, today's events, unread mail and reminders due today.
- Watchdog: every 60 s while awake - GPU temperature (nvidia-smi), RAM, disk space, battery. One calm alert
  per problem per 15 minutes.
- Watchers ("let me know when..."): a process exits, an app starts, a window title changes, or an email
  arrives from someone. Stored in watchers.json and ticked by the lightweight supervisor, so they still fire
  while Epsilon is in standby (it wakes to tell you).

This module is imported by the supervisor: keep top-level imports light (psutil, win32 and Google are lazy).
"""
import ctypes
from datetime import datetime
import logging
import re
import threading
import time
from .core import ROOT
from .storage import read_json, write_json

log = logging.getLogger("epsilon")
STATE_FILE = ROOT / "proactive_state.json"
WATCH_FILE = ROOT / "watchers.json"
AWAY_SECONDS = 2 * 3600


# ---------------------------------------------------------------------------- shared state
class ProactiveState:
    """Small persisted record: last briefing date, cached weather."""

    def __init__(self, path=STATE_FILE):
        self.path = path

    def load(self):
        try:
            data = read_json(self.path, {})
        except (OSError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def update(self, **values):
        data = self.load()
        data.update(values)
        try:
            write_json(self.path, data)
        except OSError:
            pass
        return data


# ---------------------------------------------------------------------------- presence
def user_idle_seconds():
    """Seconds since the last keyboard/mouse input on this Windows session (0 if unknown)."""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    try:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return 0.0


class Presence:
    """Notices the user coming back after being away (idle) for away_after seconds."""

    def __init__(self, away_after=AWAY_SECONDS):
        self.away_after = away_after
        self.away = False
        self.away_for = 0.0

    def update(self, idle):
        if idle >= self.away_after:
            self.away, self.away_for = True, idle
            return None
        if self.away and idle < 60:
            self.away = False
            return "return"
        return None


# ---------------------------------------------------------------------------- briefing
def _clock(moment):
    return moment.strftime("%I:%M %p").lstrip("0")


def _ordinal(day):
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def compose_briefing(now, *, reason="morning", weather=None, events=None, unread=None, reminders=()):
    """events: None (calendar not connected) or [(title, datetime | None for all-day)]."""
    greeting = "Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 18 else "Good evening"
    opening = "Welcome back, sir." if reason == "return" else f"{greeting}, sir."
    sentences = [f"{opening} It's {now:%A} the {_ordinal(now.day)}, {_clock(now)}."]
    if weather and weather.get("temp") is not None:
        line = f"In {weather['place']} it's {round(weather['temp'])} degrees"
        line += f" with {weather['sky']}" if weather.get("sky") else ""
        if weather.get("high") is not None and weather["high"] > weather["temp"] + 1:
            line += f", heading for {round(weather['high'])}"
        if (weather.get("rain_chance") or 0) >= 40:
            line += f", and a {round(weather['rain_chance'])} percent chance of rain"
        sentences.append(line + ".")
    mail = (f"{unread}{' or more' if unread >= 20 else ''} unread email{'s' if unread != 1 else ''}"
            if unread else "")
    schedule, clear = "", ""
    if events is not None:
        upcoming = [(title, at) for title, at in events if at is None or at >= now]
        if not upcoming:
            clear = "Your calendar is clear today" if not events else "There's nothing else on your calendar today"
        else:
            title, at = next(((t, a) for t, a in upcoming if a is not None), upcoming[0])
            first = f"{title} at {_clock(at)}" if at is not None else title
            left = " left" if reason == "return" else ""
            schedule = (f"{len(upcoming)} events{left} today, starting with {first}" if len(upcoming) > 1
                        else f"one event{left} today, {first}")
    if schedule:
        sentences.append(f"You have {schedule}" + (f", and {mail}." if mail else "."))
    elif clear:
        sentences.append(clear + (f", and you have {mail}." if mail else "."))
    elif mail:
        sentences.append(f"You have {mail}.")
    if reminders:
        sentences.append("Reminder" + ("s" if len(reminders) > 1 else "") + " for today: " + "; ".join(reminders[:3]) + ".")
    return " ".join(sentences)


def should_brief(state, now, reason=None):
    """'return' when the supervisor saw the user come back; 'morning' on the first wake of a new day."""
    if reason == "return":
        return "return"
    if state.get("last_briefing") != now.date().isoformat() and now.hour >= 4:
        return "morning"
    return None


def gather_briefing(config, reminders=None, reason="morning", state=None, now=None, budget=6.0):
    """Collects briefing data concurrently within a time budget and returns the spoken text."""
    from concurrent.futures import ThreadPoolExecutor, wait
    now = now or datetime.now()
    state = state or ProactiveState()
    cached = state.load().get("weather") or {}

    def get_weather():
        if not config.weather_location:
            return None
        if cached.get("location") == config.weather_location and time.time() - cached.get("at", 0) < 1800:
            return cached.get("value")
        from .knowledge import weather
        value = weather(config.weather_location)
        if value:
            state.update(weather={"location": config.weather_location, "at": time.time(), "value": value})
        return value

    def google():
        from . import google_apps
        if not google_apps.connected():
            return None, None
        apps = google_apps.GoogleApps({})
        result = apps.calendar_events("today")
        events = None
        if result.ok:
            events = []
            for item in result.data.get("events", []):
                try:
                    start = datetime.fromisoformat(item["start"]).replace(tzinfo=None) if "T" in item["start"] or " " in item["start"] else None
                except ValueError:
                    start = None
                events.append((item.get("label", "an event"), start))
        try:
            unread = apps.unread_count()
        except Exception:
            unread = None
        return events, unread

    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="epsilon-briefing")
    futures = {"weather": pool.submit(get_weather), "google": pool.submit(google)}
    wait(list(futures.values()), timeout=budget)
    pool.shutdown(wait=False, cancel_futures=True)

    def value(name, default):
        future = futures[name]
        try:
            return future.result(timeout=0) if future.done() else default
        except Exception:
            return default

    events, unread = value("google", (None, None))
    today = []
    if reminders is not None:
        end = datetime(now.year, now.month, now.day, 23, 59, 59).timestamp()
        for item in read_json(reminders.path, []):
            if not item.get("done") and item.get("trigger_time", 0) <= end:
                today.append(item.get("text", "a reminder"))
    return compose_briefing(now, reason=reason, weather=value("weather", None), events=events, unread=unread,
                            reminders=today)


# ---------------------------------------------------------------------------- system watchdog
def read_metrics():
    """GPU temperature (nvidia-smi, 3 s timeout), RAM %, free GB per fixed drive, battery."""
    import psutil
    metrics = {"ram_percent": psutil.virtual_memory().percent, "disks": [], "battery": None, "gpu_temp": None}
    for part in psutil.disk_partitions(all=False):
        if "fixed" not in (part.opts or "") and part.opts:
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except Exception:
            continue
        if usage.total > 30e9:  # ignore small recovery/boot partitions
            metrics["disks"].append((part.device[:2], usage.free / 1e9))
    try:
        battery = psutil.sensors_battery()
        if battery:
            metrics["battery"] = (battery.percent, bool(battery.power_plugged))
    except Exception:
        pass
    try:
        import subprocess
        out = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=3,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        temps = [int(v) for v in re.findall(r"\d+", out.stdout or "")]
        metrics["gpu_temp"] = max(temps) if temps else None
    except Exception:
        pass
    return metrics


class Watchdog:
    def __init__(self, config, announce, interval=60.0, cooldown=900.0, probe=read_metrics):
        self.config, self.announce = config, announce
        self.interval, self.cooldown, self.probe = interval, cooldown, probe
        self.last = {}
        self.stopped = threading.Event()

    def check(self, metrics, now=None):
        now = time.monotonic() if now is None else now
        found = []
        gpu = metrics.get("gpu_temp")
        if gpu is not None and gpu > self.config.watchdog_gpu_temp_c:
            found.append(("gpu", f"the graphics card is running hot, at {gpu} degrees"))
        ram = metrics.get("ram_percent") or 0
        if ram > 92:
            found.append(("ram", f"memory is nearly full, at {round(ram)} percent"))
        for drive, free in metrics.get("disks", []):
            if free < 10:
                found.append((f"disk:{drive}", f"drive {drive.rstrip(':')} is down to {free:.0f} gigabytes free"))
        battery = metrics.get("battery")
        if battery and battery[0] < 15 and not battery[1]:
            found.append(("battery", f"the battery is at {round(battery[0])} percent and not charging"))
        alerts = []
        for key, text in found:
            if now - self.last.get(key, -1e9) >= self.cooldown:
                self.last[key] = now
                alerts.append(text)
        return alerts

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="epsilon-watchdog").start()
        return self

    def _run(self):
        delay = 20.0  # first look shortly after waking
        while not self.stopped.wait(delay):
            delay = self.interval
            try:
                alerts = self.check(self.probe())
            except Exception as exc:
                log.warning("Watchdog: %s", exc)
                continue
            if alerts:
                text = ". Also, ".join(alerts)
                self.announce(text[0].upper() + text[1:] + ".", "alert")

    def stop(self):
        self.stopped.set()


# ---------------------------------------------------------------------------- watchers
EXPIRY = {"process_exit": 12 * 3600, "title_change": 12 * 3600, "process_start": 7 * 86400, "email": 24 * 3600}
ALIASES = {"vs code": "code.exe", "vscode": "code.exe", "visual studio code": "code.exe", "code": "code.exe",
           "chrome": "chrome.exe", "google chrome": "chrome.exe", "edge": "msedge.exe", "microsoft edge": "msedge.exe",
           "firefox": "firefox.exe", "brave": "brave.exe", "opera": "opera.exe", "opera gx": "opera.exe",
           "word": "winword.exe", "microsoft word": "winword.exe", "excel": "excel.exe", "powerpoint": "powerpnt.exe",
           "discord": "discord.exe", "spotify": "spotify.exe", "steam": "steam.exe", "obs": "obs64.exe",
           "notepad": "notepad.exe", "task manager": "taskmgr.exe", "file explorer": "explorer.exe",
           "terminal": "windowsterminal.exe", "powershell": "powershell.exe", "blender": "blender.exe"}


def resolve_exe(name, running=()):
    """'VS Code' -> code.exe; 'ffmpeg' -> a running ffmpeg.exe; falls back to '<name>.exe'."""
    text = re.sub(r"\s+(?:app|application|process|program|window)$", "", str(name or "").lower().strip(" .!?"))
    text = re.sub(r"^(?:the|my|this|that|a|an)\s+", "", text)
    if text.endswith(".exe"):
        return text
    if text in ALIASES:
        return ALIASES[text]
    compact = re.sub(r"[^a-z0-9+]", "", text)
    running = sorted(running)
    exact = next((r for r in running if r.removesuffix(".exe") == compact), None)
    if exact:
        return exact
    partial = next((r for r in running if compact and compact in r), None)
    return partial or (compact + ".exe" if compact else "")


class SystemProbes:
    def processes(self):
        import psutil
        found = {}
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name:
                found.setdefault(name, set()).add(proc.pid)
        return found

    def window_title(self, hwnd):
        try:
            import win32gui
            return win32gui.GetWindowText(hwnd) if hwnd and win32gui.IsWindow(hwnd) else None
        except Exception:
            return None

    def emails(self, query, after):
        from .google_apps import GoogleApps
        return GoogleApps({}).messages_after(query, after)


class Watchers:
    """watchers.json registry. Both processes use it: the worker adds/cancels, the supervisor ticks."""

    def __init__(self, path=WATCH_FILE):
        self.path = path
        self.lock = threading.Lock()

    def _load(self):
        try:
            items = read_json(self.path, [])
        except (OSError, ValueError):
            items = []
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    def _save(self, items):
        write_json(self.path, items)

    def add(self, kind, label, message="", now=None, **spec):
        now = time.time() if now is None else now
        with self.lock:
            items = self._load()
            number = max([int(i.get("id", 0)) for i in items] + [0]) + 1
            entry = {"id": number, "kind": kind, "label": label, "message": message, "created": now,
                     "expires": now + EXPIRY.get(kind, 12 * 3600), **spec}
            items.append(entry)
            self._save(items)
        return entry

    def active(self, now=None):
        now = time.time() if now is None else now
        return [i for i in self._load() if i.get("expires", 0) > now]

    def describe(self):
        items = self.active()
        if not items:
            return "I'm not watching anything at the moment."
        return (f"I'm watching {len(items)} thing{'s' if len(items) != 1 else ''}: "
                + "; ".join(f"{i['id']}, {i['label']}" for i in items) + ".")

    def cancel(self, which="last"):
        which = str(which or "last").lower().strip(" .!?")
        with self.lock:
            items = self._load()
            if not items:
                return []
            if which in ("all", "everything", "all of them", "all watchers"):
                chosen = items
            elif which in ("last", "latest", "that", "it", "that one", "the last one"):
                chosen = [items[-1]]
            elif which.isdigit():
                chosen = [i for i in items if str(i.get("id")) == which]
            else:
                words = set(re.findall(r"[a-z0-9]+", which)) - {"the", "watcher", "for", "watch", "my", "on"}
                chosen = [i for i in items if words and words <= set(re.findall(r"[a-z0-9]+", i["label"].lower()))]
            if not chosen:
                return []
            ids = {i["id"] for i in chosen}
            self._save([i for i in items if i["id"] not in ids])
        return chosen

    def tick(self, probes, now=None, check_email=False):
        """Returns [(entry, spoken text)] for watchers that fired; fired and expired ones are removed."""
        now = time.time() if now is None else now
        with self.lock:
            items = self._load()
            if not items:
                return []
            fired, keep, changed = [], [], False
            processes = None
            for item in items:
                if item.get("expires", 0) <= now:
                    changed = True
                    log.info("Watcher %s expired", item.get("id"))
                    continue
                kind, text = item.get("kind"), None
                try:
                    if kind in ("process_exit", "process_start"):
                        processes = processes if processes is not None else probes.processes()
                        pids = processes.get(item.get("exe", ""), set())
                        if kind == "process_exit" and not (set(item.get("pids", [])) & pids):
                            text = f"{item['label'][0].upper() + item['label'][1:]}: it has finished."
                        elif kind == "process_start":
                            new = pids - set(item.get("pids", []))
                            if new:
                                text = item.get("message") and f"You opened {item.get('app', 'it')}. You asked me to remind you: {item['message']}."
                                text = text or f"{item.get('app', 'The app')} just started."
                            elif set(item.get("pids", [])) != pids:
                                item["pids"], changed = sorted(pids), True  # closed meanwhile: next launch counts
                    elif kind == "title_change":
                        title = probes.window_title(item.get("hwnd"))
                        until = (item.get("until") or "").lower()
                        if title is None:
                            text = f"The {item.get('app', 'watched')} window has closed."
                        elif (until and until in title.lower()) or (not until and title != item.get("title")):
                            text = f"The {item.get('app', 'watched')} window changed. It now says: {title[:120]}."
                    elif kind == "email" and check_email:
                        query = " ".join(filter(None, [f"from:({item['sender']})" if item.get("sender") else "",
                                                        f"subject:({item['subject']})" if item.get("subject") else ""]))
                        new = [m for m in probes.emails(query, item.get("since", item["created"]))
                               if m["id"] not in item.get("seen", [])]
                        if new:
                            text = f"New email from {new[0]['from']}: {new[0]['subject']}."
                except Exception as exc:
                    log.warning("Watcher %s check failed: %s", item.get("id"), exc)
                if text:
                    if item.get("message") and kind != "process_start":
                        text += f" You wanted to: {item['message']}."
                    fired.append((item, text))
                    changed = True
                else:
                    keep.append(item)
            if changed:
                self._save(keep)
        return fired


class WatcherService:
    """Supervisor-side ticker: local checks every few seconds, email every 90 s, only while watchers exist."""

    def __init__(self, on_fire, watchers=None, probes=None, interval=5.0, email_interval=90.0):
        self.on_fire = on_fire
        self.watchers = watchers or Watchers()
        self.probes = probes or SystemProbes()
        self.interval, self.email_interval = interval, email_interval
        self.stopped = threading.Event()
        self.next_email = 0.0

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="epsilon-watchers").start()
        return self

    def _run(self):
        while not self.stopped.wait(self.interval):
            try:
                if not self.watchers.path.exists():
                    continue
                now = time.monotonic()
                check_email = now >= self.next_email
                if check_email:
                    self.next_email = now + self.email_interval
                for item, text in self.watchers.tick(self.probes, check_email=check_email):
                    log.info("Watcher %s fired (%s)", item.get("id"), item.get("kind"))
                    self.on_fire(text)
            except Exception as exc:
                log.warning("Watchers: %s", exc)

    def stop(self):
        self.stopped.set()


# ---------------------------------------------------------------------------- worker-side creation helpers
def watch_process(name, event="exit", message="", watchers=None, probes=None, find_window=None):
    """Creates a process/app watcher. Returns (ok, spoken message)."""
    watchers, probes = watchers or Watchers(), probes or SystemProbes()
    event = {"close": "exit", "closes": "exit", "finish": "exit", "finishes": "exit", "end": "exit", "exits": "exit",
             "open": "start", "opens": "start", "launch": "start", "starts": "start", "title": "title_change",
             "changes": "title_change"}.get(str(event).lower().strip(), str(event).lower().strip())
    running = probes.processes()
    exe = resolve_exe(name, running)
    app = re.sub(r"\.exe$", "", str(name).strip()) or exe
    if not exe:
        return False, "Which app or process should I watch?"
    if event == "exit":
        pids = sorted(running.get(exe, set()))
        if not pids:
            return False, f"{app} isn't running right now, so there's nothing to wait for."
        watchers.add("process_exit", f"{app} finishing", message, exe=exe, pids=pids, app=app)
        return True, f"I'll let you know when {app} finishes."
    if event == "start":
        watchers.add("process_start", f"{app} opening" + (f", to remind you to {message}" if message else ""),
                     message, exe=exe, pids=sorted(running.get(exe, set())), app=app)
        return True, (f"I'll remind you to {message} when you open {app}." if message
                      else f"I'll tell you when {app} starts.")
    if event == "title_change":
        hwnd, title = find_window(name) if find_window else (None, "")
        if not hwnd:
            return False, f"I couldn't find a {app} window to watch."
        watchers.add("title_change", f"the {app} window changing", message, hwnd=hwnd, title=title, app=app)
        return True, f"I'll let you know when the {app} window changes."
    return False, "I can watch for an app finishing, starting, or its window changing."


def watch_email(sender="", subject="", message="", watchers=None):
    if not (str(sender).strip() or str(subject).strip()):
        return False, "Who should the email be from, or what's the subject?"
    from . import google_apps
    if not google_apps.connected():
        return False, "Google isn't connected yet, so I can't watch your email. Run setup_google.py once."
    label = "an email" + (f" from {sender}" if sender else "") + (f" about {subject}" if subject else "")
    (watchers or Watchers()).add("email", label, message, sender=str(sender).strip(), subject=str(subject).strip(),
                                 since=int(time.time()), seen=[])
    return True, f"I'll tell you when {label} arrives."


# ---------------------------------------------------------------------------- resource investigator (Phase 15)
def _query_gpu_processes():
    """Returns [(process_name, pid, vram_mb)] via nvidia-smi, or [] if unavailable."""
    try:
        import subprocess
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rows = []
        for line in (out.stdout or "").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[0])
                vram = float(parts[2])
            except ValueError:
                continue
            name = parts[1].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            rows.append({"name": name or f"pid {pid}", "pid": pid, "vram_mb": round(vram, 1)})
        return sorted(rows, key=lambda r: r["vram_mb"], reverse=True)
    except Exception:
        return []


def top_resource_hogs(limit=3, processes=None, gpu_query=_query_gpu_processes):
    """Inspects top RAM, CPU and GPU VRAM consumers for spoken diagnostics and HUD cards.

    `processes` (optional, for tests) is an iterable of dicts: {name, pid, ram_mb, cpu_percent}.
    """
    limit = max(1, min(10, int(limit or 3)))
    if processes is None:
        import psutil
        grouped = {}
        # Prime cpu_percent cheaply once if needed; use instant sample to stay responsive.
        for proc in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
            try:
                info = proc.info
                raw_name = (info.get("name") or "").strip()
                if not raw_name or raw_name.lower() in ("system idle process", "idle", "system"):
                    continue
                name = raw_name.removesuffix(".exe")
                mem = info.get("memory_info")
                ram_mb = (mem.rss / (1024 * 1024)) if mem else 0.0
                cpu = float(info.get("cpu_percent") or 0.0)
                bucket = grouped.setdefault(name.lower(), {"name": name, "pids": [], "ram_mb": 0.0, "cpu_percent": 0.0})
                bucket["pids"].append(info.get("pid"))
                bucket["ram_mb"] += ram_mb
                bucket["cpu_percent"] += cpu
            except Exception:
                continue
        rows = [{"name": b["name"], "count": len(b["pids"]), "ram_mb": round(b["ram_mb"], 1),
                 "cpu_percent": round(b["cpu_percent"], 1)} for b in grouped.values()]
    else:
        grouped = {}
        for item in processes:
            name = str(item.get("name") or "").removesuffix(".exe").strip()
            if not name:
                continue
            bucket = grouped.setdefault(name.lower(), {"name": name, "count": 0, "ram_mb": 0.0, "cpu_percent": 0.0})
            bucket["count"] += 1
            bucket["ram_mb"] += float(item.get("ram_mb") or 0.0)
            bucket["cpu_percent"] += float(item.get("cpu_percent") or 0.0)
        rows = [{"name": b["name"], "count": b["count"], "ram_mb": round(b["ram_mb"], 1),
                 "cpu_percent": round(b["cpu_percent"], 1)} for b in grouped.values()]

    top_ram = sorted(rows, key=lambda r: r["ram_mb"], reverse=True)[:limit]
    top_cpu = sorted(rows, key=lambda r: r["cpu_percent"], reverse=True)[:limit]
    try:
        top_gpu = (gpu_query() if callable(gpu_query) else [])[:limit]
    except Exception:
        top_gpu = []

    def _fmt_mb(mb):
        return f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{round(mb)} MB"

    parts = []
    if top_ram:
        parts.append("Top memory users: " + ", ".join(f"{r['name']} ({_fmt_mb(r['ram_mb'])})" for r in top_ram) + ".")
    if top_cpu and top_cpu[0]["cpu_percent"] > 0:
        parts.append("Top CPU: " + ", ".join(
            f"{r['name']} ({round(r['cpu_percent'])}%)" for r in top_cpu if r["cpu_percent"] > 0
        ) + ".")
    if top_gpu:
        parts.append("Top GPU VRAM: " + ", ".join(f"{g['name']} ({_fmt_mb(g['vram_mb'])})" for g in top_gpu) + ".")
    summary = " ".join(parts) if parts else "System resource usage looks quiet right now."
    return {"top_ram": top_ram, "top_cpu": top_cpu, "top_gpu": top_gpu, "summary": summary}
