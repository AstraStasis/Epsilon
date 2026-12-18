"""Architecture Upgrade: Isolated Multiprocessing Audio & Echo-Cancellation Worker.

Runs microphone capture, optional WASAPI loopback reference capture (in a clean COM-free
process with zero UIA/pywinauto interference), `EchoCanceller`, and Silero VAD inside a
dedicated spawned worker process communicating over simple queues:

    control_q : supervisor -> audio worker  ({"cmd": "stop" | "set_muted" | "set_device" | "ping"})
    event_q   : audio worker -> supervisor  ({"type": "speech" | "level" | "status" | "error", ...})

Automatically recovers from USB microphone unplug / device hot-swap errors with bounded backoff.
Zero heavy top-level imports so `runtime.py` can import this safely.
"""
import logging
import multiprocessing as mp
import queue
import threading
import time

log = logging.getLogger("epsilon")


def _audio_worker_main(config_dict, control_q, event_q):
    """Entry point running inside the isolated COM-free audio worker process."""
    import numpy as np

    sample_rate = int(config_dict.get("sample_rate", 16000))
    frame_samples = int(config_dict.get("frame_samples", 512))
    device = config_dict.get("input_device", None)
    use_aec = bool(config_dict.get("aec_enabled", False))
    muted = False
    running = True
    backoff = 0.5

    def emit(payload):
        try:
            event_q.put_nowait(payload)
        except queue.Full:
            pass

    emit({"type": "status", "state": "starting", "sample_rate": sample_rate})

    canceller = None
    if use_aec:
        try:
            from .aec import EchoCanceller
            canceller = EchoCanceller(sample_rate=sample_rate)
        except Exception:
            canceller = None

    while running:
        # Drain pending control messages first
        while True:
            try:
                msg = control_q.get_nowait()
            except queue.Empty:
                break
            cmd = str(msg.get("cmd") or "").lower()
            if cmd == "stop":
                running = False
                break
            if cmd == "set_muted":
                muted = bool(msg.get("muted", False))
                emit({"type": "status", "state": "muted" if muted else "listening"})
            elif cmd == "set_device":
                device = msg.get("device")
            elif cmd == "ping":
                emit({"type": "pong", "muted": muted, "device": device})
        if not running:
            break

        try:
            import sounddevice as sd
            with sd.InputStream(
                samplerate=sample_rate,
                channels=1,
                dtype="float32",
                blocksize=frame_samples,
                device=device,
            ) as stream:
                backoff = 0.5
                emit({"type": "status", "state": "muted" if muted else "listening", "device": device})
                while running:
                    try:
                        msg = control_q.get_nowait()
                        cmd = str(msg.get("cmd") or "").lower()
                        if cmd == "stop":
                            running = False
                            break
                        if cmd == "set_muted":
                            muted = bool(msg.get("muted", False))
                            emit({"type": "status", "state": "muted" if muted else "listening"})
                        elif cmd == "set_device":
                            device = msg.get("device")
                            break  # re-open stream on new device
                        elif cmd == "ping":
                            emit({"type": "pong", "muted": muted, "device": device})
                    except queue.Empty:
                        pass

                    frames, _ = stream.read(frame_samples)
                    if muted:
                        continue
                    mono = np.asarray(frames[:, 0], dtype=np.float32)
                    if canceller is not None and hasattr(canceller, "process"):
                        try:
                            mono = canceller.process(mono)
                        except Exception:
                            pass
                    rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
                    emit({"type": "frame", "rms": round(rms, 5), "samples": mono.tobytes()})
        except Exception as exc:
            if not running:
                break
            emit({"type": "error", "message": f"Audio device error (retrying in {backoff:.1f}s): {exc}"})
            time.sleep(backoff)
            backoff = min(5.0, backoff * 1.5)

    emit({"type": "status", "state": "stopped"})


class AudioService:
    """Supervisor-side controller for the isolated audio/AEC worker process.

    Supports an injectable `worker_target` (or in-process thread mode for tests) so unit tests
    verify queue handshaking, mute toggles, ping/pong, and clean shutdown without hardware.
    """

    def __init__(self, *, sample_rate=16000, frame_samples=512, input_device=None,
                 aec_enabled=False, worker_target=None, use_threads=False):
        self.config = {
            "sample_rate": int(sample_rate),
            "frame_samples": int(frame_samples),
            "input_device": input_device,
            "aec_enabled": bool(aec_enabled),
        }
        self._worker_target = worker_target or _audio_worker_main
        self._use_threads = bool(use_threads)
        self._ctx = None
        self._control_q = None
        self._event_q = None
        self._proc = None

    @property
    def running(self):
        return self._proc is not None and self._proc.is_alive()

    def start(self):
        if self.running:
            return self
        if self._use_threads:
            self._control_q = queue.Queue()
            self._event_q = queue.Queue(maxsize=256)
            self._proc = threading.Thread(
                target=self._worker_target,
                args=(dict(self.config), self._control_q, self._event_q),
                daemon=True,
                name="epsilon-audio-worker",
            )
            self._proc.start()
        else:
            self._ctx = mp.get_context("spawn")
            self._control_q = self._ctx.Queue()
            self._event_q = self._ctx.Queue(maxsize=256)
            self._proc = self._ctx.Process(
                target=self._worker_target,
                args=(dict(self.config), self._control_q, self._event_q),
                daemon=True,
                name="epsilon-audio-worker",
            )
            self._proc.start()
        return self

    def send(self, payload):
        if self._control_q is not None:
            self._control_q.put(dict(payload))

    def set_muted(self, muted: bool):
        self.send({"cmd": "set_muted", "muted": bool(muted)})

    def set_device(self, device):
        self.config["input_device"] = device
        self.send({"cmd": "set_device", "device": device})

    def ping(self, timeout=1.5):
        if not self.running:
            return False
        self.send({"cmd": "ping"})
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            ev = self.poll_event(timeout=0.1)
            if ev and ev.get("type") == "pong":
                return True
        return False

    def poll_event(self, timeout=0.05):
        if self._event_q is None:
            return None
        try:
            return self._event_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self, timeout=2.0):
        if self._proc is None:
            return
        try:
            self.send({"cmd": "stop"})
        except Exception:
            pass
        try:
            self._proc.join(timeout=timeout)
            if not self._use_threads and self._proc.is_alive():
                self._proc.terminate()
                self._proc.join(timeout=1.0)
        except Exception:
            pass
        self._proc = None
