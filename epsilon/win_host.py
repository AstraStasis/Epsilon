"""Architecture Upgrade: Native C#/.NET Windows Capability Host Client (`protocol: 1`).

Connects to the optional compiled `winhost/EpsilonWinHost.exe` sidecar over a local Windows
Named Pipe (`\\\\.\\pipe\\epsilon-winhost`) using a versioned JSON-lines RPC protocol:

    Request : {"protocol": 1, "id": 1, "action": "foreground_window", "params": {}}
    Response: {"protocol": 1, "id": 1, "ok": true, "before": {...}, "after": {...}, "data": {...}, "message": "..."}

When the compiled C# host is not installed or disabled (default), every method cleanly signals
fallback so Epsilon automatically uses its existing Python `desktop.py`/`actions.py` backend with
zero disruption.
"""
import json
import logging
from pathlib import Path
import subprocess
import threading
import time
from .core import ROOT

log = logging.getLogger("epsilon")

PROTOCOL_VERSION = 1
DEFAULT_PIPE = r"\\.\pipe\epsilon-winhost"
DEFAULT_EXE = ROOT / "winhost" / "bin" / "Release" / "net8.0-windows" / "EpsilonWinHost.exe"


class WinHostClient:
    """Versioned JSON-lines RPC client for the optional C# Windows Capability Host."""

    def __init__(self, *, pipe_name=DEFAULT_PIPE, exe_path=DEFAULT_EXE, timeout_s=2.5,
                 auto_start=False, transport=None):
        self.pipe_name = str(pipe_name or DEFAULT_PIPE)
        self.exe_path = Path(exe_path)
        self.timeout_s = max(0.5, float(timeout_s))
        self.auto_start = bool(auto_start)
        self._transport = transport  # injectable callable(request_dict) -> response_dict for tests
        self._lock = threading.Lock()
        self._seq = 0
        self._proc = None
        self._healthy = False
        self._last_check = 0.0

    def _ensure_process(self):
        if not self.auto_start or self._transport is not None:
            return
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self.exe_path.is_file():
            return
        try:
            self._proc = subprocess.Popen(
                [str(self.exe_path), "--pipe", self.pipe_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            time.sleep(0.25)
        except Exception as exc:
            log.warning("Could not launch WinHost sidecar: %s", exc)
            self._proc = None

    def _next_id(self):
        with self._lock:
            self._seq += 1
            return self._seq

    def _rpc(self, payload):
        if callable(self._transport):
            return self._transport(payload)
        self._ensure_process()
        raw_req = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        # Windows Named Pipe file I/O (works without extra pywin32 dependencies)
        try:
            with open(self.pipe_name, "r+b", buffering=0) as pipe:
                pipe.write(raw_req)
                line = pipe.readline()
        except OSError as exc:
            raise ConnectionError(f"WinHost pipe unavailable ({self.pipe_name}): {exc}") from exc
        if not line:
            raise ConnectionError("WinHost returned an empty response.")
        return json.loads(line.decode("utf-8", errors="replace"))

    def call(self, action, params=None):
        """Calls a typed WinHost capability action with protocol validation."""
        req = {
            "protocol": PROTOCOL_VERSION,
            "id": self._next_id(),
            "action": str(action or "").strip(),
            "params": dict(params or {}),
        }
        started = time.monotonic()
        try:
            resp = self._rpc(req)
        except Exception as exc:
            self._healthy = False
            return {"ok": False, "fallback": True, "message": str(exc), "before": {}, "after": {}, "data": {}}
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        if not isinstance(resp, dict) or int(resp.get("protocol", 0)) != PROTOCOL_VERSION:
            self._healthy = False
            return {"ok": False, "fallback": True, "message": "Invalid WinHost protocol response.",
                    "before": {}, "after": {}, "data": {}}
        if resp.get("id") not in (None, req["id"]):
            return {"ok": False, "fallback": True, "message": "Mismatched WinHost RPC id.",
                    "before": {}, "after": {}, "data": {}}
        self._healthy = True
        self._last_check = time.monotonic()
        return {
            "ok": bool(resp.get("ok", False)),
            "fallback": False,
            "message": str(resp.get("message") or ""),
            "before": resp.get("before") if isinstance(resp.get("before"), dict) else {},
            "after": resp.get("after") if isinstance(resp.get("after"), dict) else {},
            "data": resp.get("data") if isinstance(resp.get("data"), dict) else {},
            "ms": elapsed_ms,
        }

    def health(self):
        """Checks whether the C# WinHost sidecar responds cleanly to protocol v1 `ping`."""
        res = self.call("ping")
        return bool(res.get("ok") and not res.get("fallback"))

    def call_or_fallback(self, action, params, fallback_fn):
        """Attempts the native WinHost first; seamlessly invokes `fallback_fn()` if unavailable."""
        res = self.call(action, params)
        if not res.get("fallback"):
            return res
        return fallback_fn()

    def close(self):
        if self._proc is not None and self._proc.poll() is None:
            try:
                self.call("shutdown")
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
        self._proc = None
        self._healthy = False
