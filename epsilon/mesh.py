"""Phase 18: Wake-on-LAN & Multi-PC Tailscale Mesh Client.

- Pure-Python Wake-on-LAN magic packet (`send_wol(mac)`) over UDP broadcast port 9.
- Multi-PC Tailscale peer registry in git-ignored `secrets/mesh.json`:
      {
        "laptop": {"url": "http://100.x.y.z:8765", "token": "...", "mac": "AA:BB:CC:DD:EE:FF"}
      }
  Lets one Epsilon node query status, forward a command, or wake another machine over Tailscale.
"""
import json
from pathlib import Path
import re
import socket
import urllib.request
from .core import ROOT
from .storage import read_json, write_json

MESH_FILE = ROOT / "secrets" / "mesh.json"
_MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")


def parse_mac(mac):
    """Normalizes a MAC address ('AA:BB:CC:DD:EE:FF' or 'aa-bb-...') to 6 raw bytes or None."""
    cleaned = re.sub(r"[:\-. ]", "", str(mac or "").strip())
    if not _MAC_RE.fullmatch(cleaned):
        return None
    return bytes.fromhex(cleaned)


def build_magic_packet(mac):
    """Builds the standard 102-byte Wake-on-LAN magic packet (`0xFF * 6 + MAC * 16`)."""
    raw = parse_mac(mac)
    if raw is None:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return b"\xff" * 6 + raw * 16


def send_wol(mac, broadcast="255.255.255.255", port=9, *, socket_factory=socket.socket):
    """Sends a Wake-on-LAN UDP magic packet to wake a LAN/tailnet device."""
    try:
        packet = build_magic_packet(mac)
    except ValueError as exc:
        return False, str(exc)
    sock = socket_factory(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (str(broadcast), int(port)))
    except Exception as exc:
        return False, f"Failed to send Wake-on-LAN packet: {exc}"
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return True, f"Sent Wake-on-LAN packet to {mac}."


class MeshRegistry:
    """Manages paired Tailscale Epsilon peer machines stored in `secrets/mesh.json`."""

    def __init__(self, path=MESH_FILE, *, http_opener=None):
        self.path = Path(path)
        self._http_opener = http_opener

    def load(self):
        data = read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def get(self, name):
        key = str(name or "").strip().lower()
        data = self.load()
        for k, v in data.items():
            if k.lower() == key and isinstance(v, dict):
                return k, v
        return None, None

    def register(self, name, url, token="", mac=""):
        key = str(name or "").strip().lower()
        if not key or not str(url or "").strip():
            return False, "Provide both a peer name and URL."
        data = self.load()
        data[key] = {"url": str(url).strip().rstrip("/"), "token": str(token or "").strip(), "mac": str(mac or "").strip()}
        write_json(self.path, data)
        return True, f"Registered mesh peer '{key}'."

    def list_peers(self):
        data = self.load()
        return [{"name": k, "url": v.get("url", ""), "has_mac": bool(v.get("mac"))}
                for k, v in sorted(data.items()) if isinstance(v, dict)]

    def wake_peer(self, name, *, socket_factory=socket.socket):
        key, peer = self.get(name)
        if not peer:
            return False, f"I don't know a peer machine named '{name}'."
        mac = peer.get("mac", "")
        if not mac:
            return False, f"No MAC address is configured for '{key}'."
        ok, msg = send_wol(mac, socket_factory=socket_factory)
        return ok, (f"Sent Wake-on-LAN signal to {key}." if ok else msg)

    def _request(self, peer, path, method="GET", body=None, timeout=6.0):
        url = peer["url"].rstrip("/") + path
        headers = {"Accept": "application/json"}
        if peer.get("token"):
            headers["Authorization"] = f"Bearer {peer['token']}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if callable(self._http_opener):
            return self._http_opener(url, method=method, headers=headers, data=data, timeout=timeout)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def peer_status(self, name):
        key, peer = self.get(name)
        if not peer:
            return False, f"I don't know a peer machine named '{name}'."
        try:
            code, payload = self._request(peer, "/api/control/overview", method="GET")
            if code >= 400:
                return False, f"{key} returned HTTP {code}."
            return True, {"peer": key, "overview": payload}
        except Exception as exc:
            return False, f"Couldn't reach {key}: {exc}"

    def peer_command(self, name, text):
        key, peer = self.get(name)
        if not peer:
            return False, f"I don't know a peer machine named '{name}'."
        try:
            code, payload = self._request(peer, "/api/control/command", method="POST", body={"text": str(text)})
            if code >= 400:
                return False, f"{key} rejected the command (HTTP {code})."
            return True, f"Sent command to {key}."
        except Exception as exc:
            return False, f"Couldn't send command to {key}: {exc}"
