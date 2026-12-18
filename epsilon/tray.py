"""System tray icon (Phase 12): Wake / Standby / Mute microphone / Open logs / Restart / Quit.

Runs on its own supervisor thread so a hidden start (run_epsilon_hidden.vbs) never needs Task Manager. pystray is
optional and imported only here, when the tray starts; without it Epsilon runs as before. The Pygame orb (ui.py) is
untouched: this is a separate Windows notification-area icon.
"""
import logging
import os
import threading

log = logging.getLogger("epsilon")

# (r, g, b) of the icon per state; muted wins over everything else
COLORS = {"standby": (70, 110, 160), "loading": (240, 190, 60), "awake": (0, 200, 255), "muted": (220, 60, 60)}
LABELS = {"standby": "standby", "loading": "waking up", "awake": "awake", "muted": "microphone muted"}


def orb(color, size=64):
    """A small glowing orb in the given colour (Pillow), echoing the on-screen orb."""
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    for ring in range(8):
        inset = 3 + ring * 3
        draw.ellipse((inset, inset, size - inset, size - inset), fill=(*color, min(255, 50 + ring * 30)))
    return image


class Tray:
    def __init__(self, supervisor):
        self.sup = supervisor
        self.icon = None
        self.shown = None
        self.stopped = threading.Event()

    def state(self):
        if getattr(self.sup, "mic_muted", False):
            return "muted"
        mode = getattr(self.sup, "mode", "standby")
        return mode if mode in ("standby", "awake") else "loading"

    # ---------------------------------------------------------------- menu actions (called on pystray's thread)
    def toggle(self, *_):
        self.sup.wake() if self.sup.mode == "standby" else self.sup.standby()

    def wake(self, *_):
        self.sup.wake()

    def standby(self, *_):
        self.sup.standby()

    def mute(self, *_):
        self.sup.set_mic_muted(not self.sup.mic_muted)
        self.refresh()

    def open_logs(self, *_):
        from .core import ROOT
        folder = ROOT / "logs"
        folder.mkdir(exist_ok=True)
        os.startfile(str(folder))  # noqa: S606 - Explorer on Epsilon's own log folder

    def restart(self, *_):
        self.sup.quit(restart=True)

    def quit(self, *_):
        self.sup.quit()

    def menu(self, pystray):
        item, separator = pystray.MenuItem, pystray.Menu.SEPARATOR
        return pystray.Menu(
            item("Wake / standby", self.toggle, default=True, visible=False),  # left click
            item("Wake", self.wake, enabled=lambda _: self.sup.mode == "standby"),
            item("Standby", self.standby, enabled=lambda _: self.sup.mode != "standby"),
            item("Mute microphone", self.mute, checked=lambda _: bool(self.sup.mic_muted)),
            separator,
            item("Open logs", self.open_logs),
            item("Restart Epsilon", self.restart),
            item("Quit Epsilon", self.quit))

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        """Show the icon (False when pystray isn't installed or the tray can't be created)."""
        try:
            import pystray
        except ImportError:
            log.info("Tray icon off: install pystray (pip install pystray) for Wake/Standby/Quit in the tray")
            return False
        try:
            self.icon = pystray.Icon("epsilon", orb(COLORS["standby"]), "Epsilon - standby", self.menu(pystray))
        except Exception:
            log.exception("Tray icon unavailable")
            return False
        threading.Thread(target=self._run, daemon=True, name="epsilon-tray").start()
        threading.Thread(target=self._watch, daemon=True, name="epsilon-tray-state").start()
        return True

    def _run(self):
        try:
            self.icon.run()
        except Exception:
            log.exception("Tray icon stopped")

    def _watch(self):
        while not self.stopped.wait(1.0):
            self.refresh()

    def refresh(self):
        state = self.state()
        if state == self.shown or self.icon is None:
            return
        self.shown = state
        try:
            self.icon.icon = orb(COLORS[state])
            self.icon.title = f"Epsilon - {LABELS[state]}"
            self.icon.update_menu()
        except Exception:
            log.debug("Tray refresh failed", exc_info=True)

    def stop(self):
        self.stopped.set()
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
