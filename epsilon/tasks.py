"""Background tasks: long jobs run off the conversation thread, so the user can keep talking.

A task gets its own cancellation token (TaskEpoch) and a DetachedBrain: a view of the brain whose epoch and
turn belong to the task. A new question, or "stop", therefore never cancels research that is still running;
"cancel that task" does. Background work never speaks or touches windows directly: it returns a result that is
announced when the user is idle (worker.py), and documents are written to files, never typed into a live window.

Two tasks run at once at most; more wait their turn. Threads are daemons, so a worker going to standby never
hangs on them (shutdown() cancels them first).
"""
import inspect
import itertools
import logging
import re
import threading
import time
from .core import Cancelled

log = logging.getLogger("epsilon")
FORWARDED = {"metric", "error", "tool", "tool_result", "plan"}  # logged by the supervisor; never UI state


class TaskEpoch:
    """Quacks like the shared multiprocessing epoch for core.check()/current(); only cancel() advances it."""

    def __init__(self):
        self.value = 0
        self._lock = threading.Lock()

    def get_lock(self):
        return self._lock

    def cancel(self):
        with self._lock:
            self.value += 1

    @property
    def cancelled(self):
        return self.value != 0


class SilentSpeech:
    """Background work never talks over the conversation."""

    def __getattr__(self, name):
        return lambda *args, **kwargs: None

    def busy(self, turn=None):
        return False

    def heard(self, turn):
        return ""


class DetachedBrain:
    """The brain as seen by one task: same config, models and memory; its own epoch, turn and (silent) voice.

    Methods are re-bound to this view, so brain._tokens() checks the task's epoch instead of the conversation's.
    Attributes it sets stay on the view, never leaking into the live conversation state."""

    def __init__(self, brain, epoch, foreground_busy=None):
        object.__setattr__(self, "_brain", brain)
        self.epoch, self.turn, self.last_turn = epoch, 0, None
        self.tts = SilentSpeech()
        self.pending_confirmation = None
        self.tasks = None  # a task never starts further background tasks
        self._busy = foreground_busy or (lambda: False)

    def emit(self, kind, turn, value):
        if kind in FORWARDED:
            self._brain.emit(kind, 0, value)

    def __getattr__(self, name):
        brain = object.__getattribute__(self, "_brain")
        static = inspect.getattr_static(type(brain), name, None)
        if inspect.isfunction(static):
            return static.__get__(self)
        return getattr(brain, name)

    def _tokens(self, *args, **kwargs):
        """Waits for a quiet moment before each model call: a local model serves the conversation first."""
        from .core import check
        deadline = time.monotonic() + 20
        while self._busy() and time.monotonic() < deadline:
            check(self.epoch, self.turn)
            time.sleep(0.2)
        return type(self._brain)._tokens(self, *args, **kwargs)


class Task:
    def __init__(self, number, label):
        self.id, self.label = number, label
        self.status = "queued"
        self.created, self.started, self.finished = time.monotonic(), None, None
        self.result = None
        self.epoch = TaskEpoch()

    def age(self, now=None):
        seconds = (now or time.monotonic()) - (self.started or self.created)
        return f"{round(seconds / 60)} minute{'s' if round(seconds / 60) != 1 else ''}" if seconds >= 90 \
            else f"{max(1, round(seconds))} seconds"


def _com_init():
    try:
        import pythoncom
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        return pythoncom
    except Exception:
        return None


class TaskManager:
    def __init__(self, brain, announce, foreground_busy=None, workers=2, com=True):
        self.brain, self.announce = brain, announce
        self.foreground_busy = foreground_busy
        self.slots = threading.Semaphore(workers)
        self.com = com
        self.lock = threading.Lock()
        self.tasks = []
        self.ids = itertools.count(1)

    def submit(self, label, job, prefix=""):
        """job(view) -> Result or str. The outcome is announced (with prefix) when it finishes."""
        task = Task(next(self.ids), label)
        with self.lock:
            self.tasks = [t for t in self.tasks if t.status in ("queued", "running")
                          or time.monotonic() - (t.finished or 0) < 600][-19:] + [task]
        threading.Thread(target=self._run, args=(task, job, prefix), daemon=True,
                         name=f"epsilon-task-{task.id}").start()
        log.info("Task %s started: %s", task.id, label)
        return task

    def _run(self, task, job, prefix):
        with self.slots:
            if task.epoch.cancelled:
                task.status = "cancelled"
                return
            com = _com_init() if self.com else None
            task.status, task.started = "running", time.monotonic()
            view = DetachedBrain(self.brain, task.epoch, self.foreground_busy)
            try:
                result = job(view)
                ok = getattr(result, "ok", True)
                task.result, task.status = result, "done" if ok else "failed"
            except Cancelled:
                task.status = "cancelled"
            except Exception as exc:
                log.exception("Task %s failed", task.id)
                from .agent import Result
                task.result, task.status = Result(False, f"I couldn't finish {task.label}: {exc}"), "failed"
            finally:
                task.finished = time.monotonic()
                if com is not None:
                    com.CoUninitialize()
        if task.epoch.cancelled:
            task.status = "cancelled"
        log.info("Task %s %s after %.1fs", task.id, task.status, task.finished - task.started)
        if task.status in ("done", "failed") and self.announce is not None:
            message = str(getattr(task.result, "message", task.result) or "")
            if task.status == "failed":
                text = f"I couldn't finish {task.label}. {message}" if not message.startswith("I couldn't") else message
            else:
                text = prefix + message
            data = getattr(task.result, "data", None) or {}
            self.announce(text, "done", data.get("offer", ""))

    # ------------------------------------------------------------------ voice queries
    def active(self):
        with self.lock:
            return [t for t in self.tasks if t.status in ("queued", "running")]

    def describe(self):
        running = self.active()
        if not running:
            recent = [t for t in self.tasks if t.status in ("done", "failed")
                      and time.monotonic() - (t.finished or 0) < 300]
            if recent:
                return f"Nothing right now. I finished {recent[-1].label} a moment ago."
            return "Nothing in the background right now."
        parts = [f"{t.label}, {'waiting to start' if t.status == 'queued' else 'for ' + t.age()}" for t in running]
        return (f"I'm working on {len(parts)} thing{'s' if len(parts) != 1 else ''}: " if len(parts) > 1
                else "I'm working on ") + "; ".join(parts) + "."

    def cancel(self, which="last"):
        which = str(which or "last").lower().strip(" .!?")
        running = self.active()
        if not running:
            return []
        if re.search(r"\b(?:all|every|everything)\b", which):
            chosen = running
        elif which.isdigit():
            chosen = [t for t in running if str(t.id) == which]
        else:
            words = set(re.findall(r"[a-z0-9]+", which)) - {"the", "that", "this", "task", "job", "last", "my",
                                                            "background", "it", "one", "latest", "a", "on", "for"}
            chosen = ([t for t in running if words <= set(re.findall(r"[a-z0-9]+", t.label.lower()))]
                      if words else running[-1:])
        for task in chosen:
            task.epoch.cancel()
            log.info("Task %s cancelled", task.id)
        return chosen

    def shutdown(self):
        for task in self.active():
            task.epoch.cancel()
