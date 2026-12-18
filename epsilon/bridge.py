"""Phone bridge: talk to Epsilon from your phone, anywhere on your tailnet.

A small FastAPI/Uvicorn server runs in a daemon thread inside the lightweight supervisor (so it answers even in
standby) and serves a PWA (epsilon/web/) plus one WebSocket:

    phone -> PC   {"type":"auth","token":...} first (anything else closes the socket with code 4401)
                  {"type":"text","text":...}            typed request (wakes Epsilon from standby)
                  {"type":"ptt","down":true|false}      push-to-talk; binary frames in between are the utterance
                  {"type":"handsfree","on":true|false}  stream binary frames continuously; the PC finds speech
                  {"type":"control","action":"wake|standby|stop|lock|screenshot"}
                  {"type":"sink","mode":"follow_me|pc|phone|both"}
                  {"type":"ping"}                       heartbeat every ~20 s; answered with {"type":"pong"}
                  binary: 16 kHz mono int16 PCM (30 ms frames)
    PC -> phone   {"type":"hello"|"state"|"volume"|"transcript"|"sink"|"screenshot"|"pause"|"resume"|"flush"|"end"|
                   "pong"}
                  binary: 8-byte header (<II turn, sample rate) + 24 kHz mono int16 PCM

Security: binds 127.0.0.1 by default and is published to your tailnet (never the internet) with
`tailscale serve` over HTTPS - which the phone needs for microphone access. A random 256-bit token is
generated into secrets/bridge.json (git-ignored); the phone gets it from the QR code (URL fragment, never sent
in a request line) or by entering a 6-digit pairing code shown by `main.py --pair` (single use, 10 minutes,
5 attempts). No access log is written; audio is never stored.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import struct
import subprocess
import threading
import time
from .core import ROOT
from .storage import read_json, write_json

log = logging.getLogger("epsilon")
WEB = Path(__file__).resolve().parent / "web"
TOKEN_FILE = ROOT / "secrets" / "bridge.json"
PAIR_FILE = ROOT / "secrets" / "bridge_pair.json"
STATIC = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
          "worklet.js": "text/javascript; charset=utf-8", "sw.js": "text/javascript; charset=utf-8",
          "style.css": "text/css; charset=utf-8", "manifest.webmanifest": "application/manifest+json",
          "icon.svg": "image/svg+xml", "dashboard.html": "text/html; charset=utf-8",
          "dashboard.js": "text/javascript; charset=utf-8", "dashboard.css": "text/css; charset=utf-8"}
SECURITY_HEADERS = {
    "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; connect-src 'self' wss: ws:; img-src 'self' data: blob:; "
                               "media-src 'self' blob:; style-src 'self'; script-src 'self'; worker-src 'self'; "
                               "frame-ancestors 'none'"}
CONTROLS = {"wake", "standby", "stop", "lock", "screenshot"}
SINKS = {"follow_me", "pc", "phone", "both"}
# Protocol-level pings are answered by the phone's network stack even while the page is throttled. A short timeout
# cut sessions whenever the phone's radio dozed (Dec 8: drops every 30-90 s), so allow a longer stall before closing.
WS_PING_INTERVAL, WS_PING_TIMEOUT = 20, 45


def _close_code(value):
    """The phone reports how its previous socket closed (1006 = dropped without a close frame)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 1000 <= value <= 4999 else None


# ---------------------------------------------------------------------------- credentials
def load_token(config, path=TOKEN_FILE):
    if getattr(config, "bridge_token", ""):
        return config.bridge_token
    try:
        token = read_json(path, {}).get("token", "")
    except (OSError, ValueError, AttributeError):
        token = ""
    if len(token) < 32:
        token = secrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, {"token": token, "created": int(time.time())})
    return token


def token_ok(expected, given):
    return isinstance(given, str) and bool(given) and hmac.compare_digest(expected.encode(), given.encode())


class PairingCodes:
    """A 6-digit code shown by `main.py --pair`, redeemable once for the token. Shared through a file so the
    command works whether Epsilon is already running or not."""

    def __init__(self, path=PAIR_FILE, clock=time.time):
        self.path, self.clock = path, clock
        self.lock = threading.Lock()

    @staticmethod
    def _hash(code):
        return hashlib.sha256(("epsilon-pair:" + str(code).strip()).encode()).hexdigest()

    def create(self, minutes=10):
        code = f"{secrets.randbelow(1_000_000):06d}"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {"hash": self._hash(code), "expires": self.clock() + minutes * 60, "attempts": 0})
        return code

    def redeem(self, code):
        with self.lock:
            try:
                data = read_json(self.path, None)
            except (OSError, ValueError):
                data = None
            if not isinstance(data, dict) or self.clock() > data.get("expires", 0) or data.get("attempts", 0) >= 5:
                return False
            data["attempts"] = data.get("attempts", 0) + 1
            if hmac.compare_digest(data.get("hash", ""), self._hash(code)):
                self.path.unlink(missing_ok=True)
                return True
            write_json(self.path, data)
            return False


# ---------------------------------------------------------------------------- server
class Bridge:
    """handler: on_connected(bool), on_text(str), on_ptt(bool), on_handsfree(bool), on_audio(bytes),
    on_control(str), on_sink(str). All are called on the bridge's event-loop thread and must not block."""

    def __init__(self, config, handler, token=None, pairing=None):
        self.config, self.handler = config, handler
        self.token = token or load_token(config)
        self.pairing = pairing or PairingCodes()
        self.loop = self.client = self.outbox = self.server = None
        self.state = {"state": "sleep", "mode": "standby", "sink": getattr(config, "audio_sink", "follow_me")}
        self.failures = []
        self.started = threading.Event()

    @property
    def connected(self):
        return self.client is not None

    # ------------------------------------------------------------------ app
    def app(self):
        from fastapi import FastAPI, Request, WebSocket
        from fastapi.responses import JSONResponse, Response
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        def static(name):
            path = WEB / name
            if name not in STATIC or not path.is_file():
                return Response(status_code=404)
            return Response(path.read_bytes(), media_type=STATIC[name], headers=SECURITY_HEADERS)

        def _auth_ok(request: Request):
            header = request.headers.get("authorization", "")
            if not header.lower().startswith("bearer "):
                return False
            return token_ok(self.token, header[7:].strip())

        @app.get("/")
        async def index():
            return static("index.html")

        @app.get("/dashboard")
        async def dashboard():
            return static("dashboard.html")

        @app.get("/api/control/overview")
        async def control_overview(request: Request):
            if not _auth_ok(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            provider = getattr(self.handler, "control_overview", None)
            if callable(provider):
                try:
                    data = provider()
                    if isinstance(data, dict):
                        return JSONResponse(data, headers={"Cache-Control": "no-store"})
                except Exception as exc:
                    log.warning("Control overview provider error: %s", exc)
            return JSONResponse({**self.state, "connected": self.connected}, headers={"Cache-Control": "no-store"})

        @app.get("/api/control/memory")
        async def control_memory(request: Request, q: str = ""):
            if not _auth_ok(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            from .memory import LongTermMemory
            mem = LongTermMemory()
            try:
                items = mem.list_facts_with_ids(query=q, limit=40)
            finally:
                mem.close()
            return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})

        @app.delete("/api/control/memory/{row_id}")
        async def control_memory_delete(row_id: int, request: Request):
            if not _auth_ok(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            from .memory import LongTermMemory
            mem = LongTermMemory()
            try:
                deleted = mem.delete_fact_by_id(row_id)
            finally:
                mem.close()
            return JSONResponse({"deleted": bool(deleted)}, headers={"Cache-Control": "no-store"})

        @app.post("/api/control/action")
        async def control_action(request: Request):
            if not _auth_ok(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            try:
                body = await request.json()
            except Exception:
                body = {}
            action = str((body or {}).get("action", "")).strip().lower()
            if action in CONTROLS:
                self.handler.on_control(action)
                return JSONResponse({"ok": True, "action": action})
            if action == "sentry_toggle":
                fn = getattr(self.handler, "on_sentry_toggle", None)
                armed = bool(fn()) if callable(fn) else False
                return JSONResponse({"ok": True, "armed": armed})
            return JSONResponse({"error": "unknown action"}, status_code=400)

        @app.post("/api/control/command")
        async def control_command(request: Request):
            if not _auth_ok(request):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            try:
                body = await request.json()
            except Exception:
                body = {}
            text = str((body or {}).get("text", "")).strip()[:2000]
            if not text:
                return JSONResponse({"error": "empty command"}, status_code=400)
            self.handler.on_text(text)
            return JSONResponse({"ok": True})

        @app.get("/{name}")
        async def asset(name: str):
            return static(name)

        @app.post("/pair")
        async def pair(request: Request):
            now = time.monotonic()
            self.failures = [t for t in self.failures if now - t < 60]
            if len(self.failures) >= 10:
                return JSONResponse({"error": "too many attempts"}, status_code=429)
            try:
                code = str((await request.json()).get("code", ""))[:12]
            except Exception:
                code = ""
            if code and self.pairing.redeem(code):
                log.info("Phone bridge: a device paired with a pairing code")
                return JSONResponse({"token": self.token}, headers={"Cache-Control": "no-store"})
            self.failures.append(now)
            return JSONResponse({"error": "invalid or expired code"}, status_code=403)

        @app.websocket("/ws")
        async def socket_endpoint(socket: WebSocket):
            await self.session(socket)

        return app

    async def session(self, socket):
        await socket.accept()
        try:
            first = json.loads(await asyncio.wait_for(socket.receive_text(), timeout=5))
        except Exception:
            first = {}
        if not isinstance(first, dict) or first.get("type") != "auth" or not token_ok(self.token, first.get("token")):
            log.warning("Phone bridge: rejected a connection without a valid token")
            await socket.close(code=4401)
            return
        previous, outbox = self.client, asyncio.Queue(maxsize=600)
        self.loop = asyncio.get_running_loop()  # the loop that owns this session's outbox
        self.client, self.outbox = socket, outbox
        if previous is not None:
            try:
                await previous.close(code=4000)  # a newer session from the phone replaces the old one
            except Exception:
                pass
        last_close = _close_code(first.get("last_close"))
        log.info("Phone bridge: phone connected%s",
                 f" (its previous connection closed with code {last_close})" if last_close else "")
        self.handler.on_connected(True)
        await socket.send_text(json.dumps({"type": "hello", **self.state}))
        sender = asyncio.create_task(self._sender(socket, outbox))
        close_code = None
        try:
            while True:
                message = await socket.receive()
                if message.get("type") == "websocket.disconnect":
                    close_code = message.get("code")
                    break
                if message.get("bytes") is not None:
                    data = message["bytes"]
                    if 0 < len(data) <= 32000 and len(data) % 2 == 0:
                        self.handler.on_audio(data)
                elif message.get("text"):
                    self.dispatch(message["text"])
        except Exception as exc:
            if type(exc).__name__ != "WebSocketDisconnect":
                log.warning("Phone bridge session ended: %s", exc)
            close_code = getattr(exc, "code", close_code)
        finally:
            sender.cancel()
            if self.client is socket:
                self.client = self.outbox = None
                log.info("Phone bridge: phone disconnected%s", f" (code {close_code})" if close_code else "")
                self.handler.on_connected(False)

    def dispatch(self, text):
        try:
            data = json.loads(text)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if kind == "ping":  # application heartbeat: lets the phone notice a half-open socket and reconnect
            self._post({"type": "pong"}, droppable=True)
        elif kind == "text" and isinstance(data.get("text"), str) and data["text"].strip():
            self.handler.on_text(data["text"].strip()[:2000])
        elif kind == "ptt":
            self.handler.on_ptt(bool(data.get("down")))
        elif kind == "handsfree":
            self.handler.on_handsfree(bool(data.get("on")))
        elif kind == "control" and data.get("action") in CONTROLS:
            self.handler.on_control(data["action"])
        elif kind == "sink" and data.get("mode") in SINKS:
            self.handler.on_sink(data["mode"])
        elif kind == "camera_frame" and isinstance(data.get("jpeg"), str) and 0 < len(data["jpeg"]) <= 750_000:
            fn = getattr(self.handler, "on_camera_frame", None)
            if callable(fn):
                fn(data["jpeg"], str(data.get("question") or "").strip()[:500])
        elif kind == "drop" and data.get("kind") in ("text", "file"):
            fn = getattr(self.handler, "on_drop", None)
            if callable(fn):
                fn({
                    "kind": data["kind"],
                    "name": str(data.get("name") or "")[:120],
                    "text": str(data.get("text") or "")[:50000],
                    "data_b64": str(data.get("data_b64") or "") if len(str(data.get("data_b64") or "")) <= 14_000_000 else "",
                })

    @staticmethod
    async def _sender(socket, outbox):
        while True:
            item = await outbox.get()
            if isinstance(item, (bytes, bytearray)):
                await socket.send_bytes(bytes(item))
            else:
                await socket.send_text(json.dumps(item))

    # ------------------------------------------------------------------ thread-safe sending
    def _post(self, item, droppable=False):
        loop, outbox = self.loop, self.outbox
        if loop is None or outbox is None:
            return False

        def put():
            if outbox.full():
                if droppable:
                    return
                try:
                    outbox.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            outbox.put_nowait(item)
        try:
            loop.call_soon_threadsafe(put)
        except RuntimeError:  # loop closed
            return False
        return True

    def send(self, message, droppable=False):
        # Remembered for the next phone's hello. A sink message carries its value in "mode" too.
        key = {"state": "state", "mode": "mode", "sink": "mode"}.get(message.get("type"))
        if key is not None:
            self.state[message["type"]] = message[key]
        return self._post(message, droppable)

    def forward_audio(self, message):
        """Speech's phone messages: ("audio", turn, rate, pcm) | ("pause"|"resume"|"flush"|"end", turn)."""
        kind, turn = message[0], message[1]
        if kind == "audio":
            return self._post(struct.pack("<II", turn & 0xFFFFFFFF, message[2]) + message[3])
        return self._post({"type": kind, "turn": turn})

    # ------------------------------------------------------------------ lifecycle
    def host(self):
        host = getattr(self.config, "bridge_host", "127.0.0.1") or "127.0.0.1"
        if host == "tailscale":  # plain HTTP on the tailnet address: text and playback only (no phone mic)
            host = tailscale_ip() or "127.0.0.1"
        return host

    def start(self):
        threading.Thread(target=self._serve, daemon=True, name="epsilon-bridge").start()
        return self

    def _serve(self):
        # uvicorn calls sys.exit() when it can't bind the port (e.g. another copy still holds it): catch that too,
        # log it, and retry so the phone page comes back once the port is free.
        import uvicorn
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        self.started.set()
        delay = 2
        while True:
            config = uvicorn.Config(self.app(), host=self.host(), port=int(self.config.bridge_port),
                                    log_level="warning", access_log=False, ws_max_size=1 << 20,
                                    ws_ping_interval=WS_PING_INTERVAL, ws_ping_timeout=WS_PING_TIMEOUT,
                                    lifespan="off")
            self.server = uvicorn.Server(config)
            self.server.install_signal_handlers = lambda: None
            try:
                log.info("Phone bridge starting on %s:%s", config.host, config.port)
                loop.run_until_complete(self.server.serve())
            except (Exception, SystemExit):
                log.exception("Phone bridge failed (port %s busy?)", config.port)
            if self.server.should_exit:
                return  # stop() was called
            log.warning("Phone bridge not running; retrying in %s s", delay)
            time.sleep(delay)
            delay = min(30, delay * 2)

    def stop(self):
        if self.server is not None:
            self.server.should_exit = True


# ---------------------------------------------------------------------------- tailscale + pairing CLI
def tailscale_exe():
    found = shutil.which("tailscale")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", "")):
        path = Path(base or "") / "Tailscale" / "tailscale.exe"
        if base and path.is_file():
            return str(path)
    return None


def _tailscale(*args, timeout=15):
    exe = tailscale_exe()
    if not exe:
        raise FileNotFoundError("Tailscale isn't installed on this PC.")
    done = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8-sig", errors="replace",
                          timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def tailscale_status():
    code, out = _tailscale("status", "--json")
    if code != 0:
        raise RuntimeError(out.strip()[:300] or "tailscale status failed")
    return json.loads(out[out.find("{"):])


def tailscale_ip():
    try:
        code, out = _tailscale("ip", "-4", timeout=5)
        return out.split()[0] if code == 0 and out.strip() else None
    except Exception:
        return None


def pairing_url(dns_name, token):
    return f"https://{dns_name.rstrip('.')}/#token={token}"


def _set_bridge_enabled(path=ROOT / "epsilon.json"):
    data = read_json(path, {}) if path.exists() else {}
    if data.get("bridge_enabled") is True:
        return False
    data["bridge_enabled"] = True
    write_json(path, data)
    return True


def _show_qr(url):
    try:
        import segno
    except ImportError:
        print("(Install the small 'segno' package to show a QR code here: uv pip install segno)")
        return
    segno.make(url, error="m").terminal(compact=True)


def pair_cli(config):
    """main.py --pair: publish the bridge to the tailnet over HTTPS and pair the phone."""
    token = load_token(config)
    print("Epsilon phone pairing\n")
    try:
        status = tailscale_status()
    except FileNotFoundError:
        print("Tailscale isn't installed on this PC. Install it from https://tailscale.com/download, sign in on "
              "the PC and the phone with the same account, then run this again.")
        return 1
    except Exception as exc:
        print(f"Couldn't read Tailscale's status ({exc}). Is Tailscale running and signed in?")
        return 1
    if status.get("BackendState") != "Running":
        print(f"Tailscale isn't connected (state: {status.get('BackendState')}). Open Tailscale and sign in.")
        return 1
    dns = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
    phones = [p for p in (status.get("Peer") or {}).values() if p.get("OS") in ("android", "iOS")]
    print(f"This PC on your tailnet: {dns}")
    print("Phones on your tailnet: " + (", ".join(f"{p.get('HostName')} ({'online' if p.get('Online') else 'offline'})"
                                                  for p in phones) or "none yet - install Tailscale on the phone"))
    if not status.get("CertDomains"):
        print("\nHTTPS certificates are not enabled for your tailnet yet. Phones only allow the microphone on "
              "HTTPS pages, so this is needed once:\n"
              "  1. Open https://login.tailscale.com/admin/dns\n"
              "  2. Under 'HTTPS Certificates', click Enable.\n"
              "  3. Run  main.py --pair  again.\n"
              "(Without it you can still set \"bridge_host\": \"tailscale\" for text and playback over plain HTTP.)")
        return 2
    port = int(config.bridge_port)
    print(f"\nThis publishes Epsilon's phone page to your tailnet only (not the internet):\n"
          f"  tailscale serve --bg --https=443 http://127.0.0.1:{port}")
    if input("Go ahead? [Y/n] ").strip().lower() not in ("", "y", "yes"):
        print("Nothing changed.")
        return 1
    code, out = _tailscale("serve", "--bg", "--https=443", f"http://127.0.0.1:{port}", timeout=60)
    if code != 0:
        print("tailscale serve failed:\n" + out.strip()[:600])
        return 1
    if not getattr(config, "bridge_enabled", False):
        if input('Turn the bridge on in epsilon.json ("bridge_enabled": true)? [Y/n] ').strip().lower() in ("", "y", "yes"):
            _set_bridge_enabled()
            print("Enabled. Restart Epsilon for it to take effect.")
    url = pairing_url(dns, token)
    print("\nOn your phone (Tailscale connected), scan this code, or open the address below:\n")
    _show_qr(url)
    pairing = PairingCodes().create()
    print(f"\n  https://{dns}/\n  Pairing code: {pairing[:3]} {pairing[3:]}  (valid 10 minutes, single use)\n")
    print("Then use 'Add to Home screen' in the browser menu to install it like an app.")
    print("To stop publishing it later: tailscale serve --https=443 off")
    return 0
