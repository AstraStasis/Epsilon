"""Phase 17: Voice-Controlled Screen Clip Recorder (local ffmpeg + NVIDIA NVENC).

Starts/stops desktop recordings or grabs fixed-length clips into `Videos/Epsilon/` using local
`ffmpeg` (`gdigrab`). Automatically prefers `h264_nvenc` (near-zero CPU cost on RTX 3050) and
falls back cleanly to `libx264` ultrafast if NVENC isn't available.
"""
from datetime import datetime
import logging
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

log = logging.getLogger("epsilon")
DEFAULT_VIDEOS_DIR = Path.home() / "Videos" / "Epsilon"


def _safe_slug(name):
    cleaned = re.sub(r"[^A-Za-z0-9 _-]+", "", str(name or "").strip())
    return re.sub(r"\s+", "_", cleaned)[:48] or "capture"


def has_nvenc(ffmpeg="ffmpeg", runner=subprocess.run):
    """Checks whether local ffmpeg exposes the h264_nvenc encoder."""
    try:
        out = runner(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "h264_nvenc" in (out.stdout or "")
    except Exception:
        return False


def build_ffmpeg_args(output_path, *, ffmpeg="ffmpeg", fps=30, duration=None, use_nvenc=True):
    """Builds the deterministic ffmpeg command list for desktop MP4 recording."""
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "gdigrab", "-framerate", str(max(10, min(60, int(fps)))),
        "-i", "desktop",
    ]
    if duration is not None and float(duration) > 0:
        cmd += ["-t", f"{float(duration):.1f}"]
    if use_nvenc:
        cmd += ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "24", "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p"]
    cmd += ["-movflags", "+faststart", str(output_path)]
    return cmd


class ScreenRecorder:
    """Manages active screen recording and instant timed clips."""

    def __init__(self, output_dir=DEFAULT_VIDEOS_DIR, ffmpeg="ffmpeg", *, popen=subprocess.Popen,
                 which=shutil.which, nvenc_probe=None):
        self.output_dir = Path(output_dir)
        self.ffmpeg = ffmpeg
        self._popen = popen
        self._which = which
        self._nvenc_probe = nvenc_probe
        self._lock = threading.Lock()
        self._proc = None
        self._current_path = None
        self._started_at = 0.0
        self._last_saved = None

    def _ffmpeg_bin(self):
        return self._which(self.ffmpeg) if callable(self._which) else self.ffmpeg

    def _use_nvenc(self, exe):
        if callable(self._nvenc_probe):
            return bool(self._nvenc_probe(exe))
        return has_nvenc(exe)

    @property
    def recording(self):
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start_recording(self, name="", fps=30, duration=None):
        exe = self._ffmpeg_bin()
        if not exe:
            return False, "ffmpeg isn't installed or on PATH yet, so I can't record the screen."
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return False, "Screen recording is already running."
            self.output_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = self.output_dir / f"{stamp}_{_safe_slug(name)}.mp4"
            args = build_ffmpeg_args(out_path, ffmpeg=exe, fps=fps, duration=duration, use_nvenc=self._use_nvenc(exe))
            try:
                self._proc = self._popen(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:
                self._proc = None
                return False, f"Couldn't start screen recording: {exc}"
            self._current_path = out_path
            self._started_at = time.monotonic()
        return True, f"Started recording the screen to {out_path.name}."

    def stop_recording(self):
        with self._lock:
            proc = self._proc
            out_path = self._current_path
            elapsed = max(0.0, time.monotonic() - self._started_at) if self._started_at else 0.0
            self._proc = None
            self._current_path = None
            self._started_at = 0.0
        if proc is None:
            return False, "No screen recording is currently active."
        try:
            if proc.poll() is None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.write(b"q\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5.0)
                except Exception:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:
                        proc.kill()
        except Exception as exc:
            log.warning("Stopping ffmpeg failed: %s", exc)
        self._last_saved = out_path
        return True, f"Saved {round(elapsed)}s screen recording to {out_path}."

    def record_clip(self, seconds=30, name="clip", fps=30):
        """Records a fixed-duration clip synchronously (or returns immediately via start_recording)."""
        secs = max(3, min(300, int(round(float(seconds or 30)))))
        ok, msg = self.start_recording(name=name, fps=fps, duration=secs)
        if not ok:
            return False, msg
        return True, f"Recording a {secs}-second screen clip to {self._current_path.name}."

    def status(self):
        with self._lock:
            active = self._proc is not None and self._proc.poll() is None
            return {
                "recording": active,
                "current_file": str(self._current_path) if active and self._current_path else "",
                "elapsed_s": round(time.monotonic() - self._started_at, 1) if active else 0.0,
                "last_saved": str(self._last_saved) if self._last_saved else "",
            }
