"""Auto-ducking: lower other apps' audio while the user speaks and while Epsilon talks.

Runs in the lightweight supervisor (pycaw/comtypes only, imported lazily; no Torch or models). A dedicated
COM thread applies the fades, so the microphone loop never blocks on Windows audio calls.

Reasons are reference counted: overlapping speech onset and TTS playback keep the duck until the last reason
ends. Original per-session volumes are restored when that happens, at standby, at exit and - if Epsilon died
while ducked - at the next start (Windows remembers per-app volume, so a crash would otherwise leave an app
quiet for good). A session the user re-adjusted while ducked keeps the user's level.
"""
import atexit
import json
import logging
import os
import threading
import time
from .core import ROOT

log = logging.getLogger("epsilon")
STATE_FILE = ROOT / "duck_state.json"
TOLERANCE = 0.02  # a session within this of the ducked level was not touched by the user


def own_pids():
    """Epsilon's supervisor and every child (awake worker, standby voice): never duck ourselves."""
    pids = {os.getpid()}
    try:
        import psutil
        pids.update(child.pid for child in psutil.Process().children(recursive=True))
    except Exception:
        pass
    return pids


def system_sessions():
    from pycaw.pycaw import AudioUtilities
    return AudioUtilities.GetAllSessions()


def _name(session):
    try:
        return (session.Process.name() if session.Process else "") or ""
    except Exception:
        return ""


def _key(session):
    return (session.ProcessId, str(getattr(session, "InstanceIdentifier", "") or ""))


class Ducker:
    def __init__(self, level=0.2, fade_ms=120, restore_ms=250, hold_ms=600, sessions=system_sessions,
                 pids=own_pids, state_file=STATE_FILE, sleep=time.sleep):
        self.level = max(0.0, min(1.0, float(level)))
        self.fade_ms, self.restore_ms, self.hold_ms = fade_ms, restore_ms, hold_ms
        self.sessions, self.pids, self.state_file, self.sleep = sessions, pids, state_file, sleep
        self.reasons = set()
        self.saved = {}            # session key -> {"name", "pid", "original", "target"}
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.release_at = 0.0
        self.thread = None

    # ------------------------------------------------------------------ public, non-blocking
    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True, name="epsilon-ducking")
            self.thread.start()
            atexit.register(self.close)
        return self

    def duck(self, reason="default"):
        with self.lock:
            self.reasons.add(reason)
        self.wake.set()

    def restore(self, reason="default"):
        with self.lock:
            if reason not in self.reasons:
                return
            self.reasons.discard(reason)
            if not self.reasons:
                self.release_at = time.monotonic() + self.hold_ms / 1000
        self.wake.set()

    @property
    def wanted(self):
        with self.lock:
            return bool(self.reasons)

    def close(self, timeout=2.0):
        """Restores every ducked session (called at exit)."""
        with self.lock:
            self.reasons.clear()
            self.release_at = 0.0
        self.closed.set()
        self.wake.set()
        if self.thread is not None and self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout)
        if self.saved:  # thread gone or too slow: restore inline
            self._with_com(lambda: self.apply_restore(fade=False))

    # ------------------------------------------------------------------ worker thread
    def _with_com(self, fn):
        try:
            import pythoncom
            pythoncom.CoInitializeEx(0)
        except Exception:
            pythoncom = None
        try:
            return fn()
        except Exception as exc:
            log.warning("Audio ducking: %s", exc)
        finally:
            if pythoncom:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def _run(self):
        def loop():
            self.recover()
            rescan, was_wanted = 0.0, False
            while not self.closed.is_set():
                self.wake.wait(0.25)
                self.wake.clear()
                now = time.monotonic()
                wanted = self.wanted
                try:
                    if wanted:
                        if not was_wanted or now >= rescan:  # rescans catch apps that start playing mid-duck
                            self.apply_duck()
                            rescan = now + 1.0
                    elif self.saved and now >= self.release_at:
                        self.apply_restore()
                except Exception as exc:
                    log.warning("Audio ducking: %s", exc)
                was_wanted = wanted
            self.apply_restore(fade=False)
        self._with_com(loop)

    # ------------------------------------------------------------------ synchronous core (tested directly)
    def _fade(self, moves, ms):
        """moves: [(volume interface, start, end)] faded together in ~20 ms steps."""
        if not moves:
            return
        steps = max(1, int(ms // 20))
        for step in range(1, steps + 1):
            for volume, start, end in moves:
                try:
                    volume.SetMasterVolume(max(0.0, min(1.0, start + (end - start) * step / steps)), None)
                except Exception:
                    pass
            if step < steps:
                self.sleep(ms / steps / 1000)

    def apply_duck(self):
        own = self.pids()
        moves = []
        for session in self.sessions():
            pid = session.ProcessId
            if not pid or pid in own or session.Process is None:
                continue  # pid 0 is the system-sounds session
            key = _key(session)
            if key in self.saved:
                continue
            try:
                volume = session.SimpleAudioVolume
                original = float(volume.GetMasterVolume())
            except Exception:
                continue
            target = round(original * self.level, 4)
            self.saved[key] = {"name": _name(session), "pid": pid, "original": original, "target": target}
            moves.append((volume, original, target))
        if moves:
            self._persist()
            self._fade(moves, self.fade_ms)
        return len(moves)

    def apply_restore(self, fade=True):
        if not self.saved:
            return 0
        present = {}
        try:
            present = {_key(s): s for s in self.sessions()}
        except Exception:
            pass
        moves = []
        for key, entry in list(self.saved.items()):
            session = present.get(key)
            if session is None:
                continue
            try:
                volume = session.SimpleAudioVolume
                level = float(volume.GetMasterVolume())
            except Exception:
                continue
            if abs(level - entry["target"]) <= TOLERANCE:
                moves.append((volume, level, entry["original"]))
            # Otherwise the user changed this app's volume while ducked: keep their choice.
        self._fade(moves, self.restore_ms if fade else 0)
        self.saved.clear()
        self._persist()
        return len(moves)

    def recover(self):
        """After a crash while ducked, put sessions still at the ducked level back to their original level."""
        try:
            entries = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        restored = 0
        try:
            for session in self.sessions():
                name = _name(session)
                match = next((e for e in entries if e.get("pid") == session.ProcessId and e.get("name") == name), None) \
                    or next((e for e in entries if name and e.get("name") == name), None)
                if not match:
                    continue
                volume = session.SimpleAudioVolume
                if abs(float(volume.GetMasterVolume()) - float(match["target"])) <= TOLERANCE:
                    volume.SetMasterVolume(float(match["original"]), None)
                    restored += 1
        finally:
            try:
                self.state_file.unlink()
            except OSError:
                pass
        if restored:
            log.info("Restored %d app volume(s) left ducked by a previous run", restored)
        return restored

    def _persist(self):
        try:
            if self.saved:
                tmp = self.state_file.with_name(self.state_file.name + ".tmp")
                tmp.write_text(json.dumps(list(self.saved.values())), encoding="utf-8")
                tmp.replace(self.state_file)
            elif self.state_file.exists():
                self.state_file.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------- per-app voice audio mixer (Phase 15)
APP_AUDIO_ALIASES = {
    "spotify": ("spotify",),
    "discord": ("discord",),
    "chrome": ("chrome",),
    "google chrome": ("chrome",),
    "opera": ("opera",),
    "opera gx": ("opera",),
    "firefox": ("firefox",),
    "edge": ("msedge",),
    "microsoft edge": ("msedge",),
    "brave": ("brave",),
    "browser": ("opera", "chrome", "msedge", "firefox", "brave"),
    "youtube": ("opera", "chrome", "msedge", "firefox", "brave"),
    "vlc": ("vlc",),
    "media player": ("microsoft.media.player", "wmplayer", "vlc"),
    "steam": ("steam", "steamwebhelper"),
    "obs": ("obs64", "obs32"),
    "zoom": ("zoom",),
    "teams": ("ms-teams", "teams"),
}


def _with_com_inline(fn):
    try:
        import pythoncom
        pythoncom.CoInitializeEx(0)
    except Exception:
        pythoncom = None
    try:
        return fn()
    finally:
        if pythoncom:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


def _match_app_sessions(app_name, sessions=system_sessions, pids=own_pids):
    """Returns matching WASAPI audio sessions for `app_name`, never including Epsilon's own processes."""
    raw = str(app_name or "").strip().lower()
    raw = raw.removesuffix(".exe").strip()
    if not raw:
        return []
    targets = APP_AUDIO_ALIASES.get(raw, (raw,))
    own = pids()
    matched = []
    for session in sessions():
        pid = getattr(session, "ProcessId", 0)
        if not pid or pid in own or getattr(session, "Process", None) is None:
            continue
        proc = _name(session).lower().removesuffix(".exe")
        if not proc:
            continue
        if any(t == proc or t in proc or proc in t for t in targets):
            matched.append(session)
    return matched


def list_audio_apps(sessions=system_sessions, pids=own_pids):
    """Lists active audio-producing applications (excluding Epsilon itself) with volume % and mute state."""
    def _scan():
        own = pids()
        out = []
        for session in sessions():
            pid = getattr(session, "ProcessId", 0)
            if not pid or pid in own or getattr(session, "Process", None) is None:
                continue
            name = _name(session)
            if not name:
                continue
            try:
                vol = session.SimpleAudioVolume
                level = round(float(vol.GetMasterVolume()) * 100)
                muted = bool(vol.GetMute())
            except Exception:
                continue
            out.append({"name": name.removesuffix(".exe"), "process": name, "pid": pid,
                        "volume": level, "muted": muted})
        return out
    return _with_com_inline(_scan)


def set_app_volume(app_name, percent, sessions=system_sessions, pids=own_pids):
    """Sets a specific app's Windows mixer volume (0-100) without touching master volume."""
    target = max(0, min(100, int(round(float(percent)))))

    def _apply():
        matched = _match_app_sessions(app_name, sessions=sessions, pids=pids)
        if not matched:
            return False, f"I couldn't find an active audio session for {app_name}.", 0
        applied = 0
        for session in matched:
            try:
                vol = session.SimpleAudioVolume
                vol.SetMasterVolume(target / 100.0, None)
                if target > 0:
                    try:
                        vol.SetMute(0, None)
                    except Exception:
                        pass
                applied += 1
            except Exception:
                continue
        if not applied:
            return False, f"I couldn't adjust {app_name}'s volume.", 0
        return True, f"Set {app_name} volume to {target} percent.", applied

    return _with_com_inline(_apply)


def adjust_app_volume(app_name, delta_percent, sessions=system_sessions, pids=own_pids):
    """Raises or lowers a specific app's mixer volume by `delta_percent` (-100..+100)."""
    delta = int(round(float(delta_percent)))

    def _apply():
        matched = _match_app_sessions(app_name, sessions=sessions, pids=pids)
        if not matched:
            return False, f"I couldn't find an active audio session for {app_name}.", 0
        levels = []
        for session in matched:
            try:
                vol = session.SimpleAudioVolume
                cur = float(vol.GetMasterVolume()) * 100.0
                nxt = max(0.0, min(100.0, cur + delta))
                vol.SetMasterVolume(nxt / 100.0, None)
                levels.append(round(nxt))
            except Exception:
                continue
        if not levels:
            return False, f"I couldn't adjust {app_name}'s volume.", 0
        avg = round(sum(levels) / len(levels))
        verb = "Raised" if delta >= 0 else "Lowered"
        return True, f"{verb} {app_name} to {avg} percent.", len(levels)

    return _with_com_inline(_apply)


def mute_app(app_name, muted=True, sessions=system_sessions, pids=own_pids):
    """Mutes or unmutes a specific application's Windows audio session."""
    flag = 1 if muted else 0

    def _apply():
        matched = _match_app_sessions(app_name, sessions=sessions, pids=pids)
        if not matched:
            return False, f"I couldn't find an active audio session for {app_name}.", 0
        applied = 0
        for session in matched:
            try:
                session.SimpleAudioVolume.SetMute(flag, None)
                applied += 1
            except Exception:
                continue
        if not applied:
            return False, f"I couldn't {'mute' if muted else 'unmute'} {app_name}.", 0
        return True, f"{'Muted' if muted else 'Unmuted'} {app_name}.", applied

    return _with_com_inline(_apply)
