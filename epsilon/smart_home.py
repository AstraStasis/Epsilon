"""Smart home: Home Assistant's local REST API, plus optional LAN device presets and scene macros.

Nothing runs until secrets/ha.json (git-ignored) exists:

    {
      "url": "http://homeassistant.local:8123",
      "token": "<long-lived access token: Home Assistant > your profile > Security>",
      "scenes": {
        "movie mode": [{"entity": "light.living_room", "action": "set", "value": "15"}, "media_player.tv"],
        "work mode": ["scene.focus", {"lan": "desk lamp", "action": "on"}]
      },
      "lan": {
        "desk lamp": {"on": "http://192.168.1.40/cm?cmnd=Power%20On", "off": "http://192.168.1.40/cm?cmnd=Power%20Off"}
      }
    }

Every section is optional. Devices are found by their Home Assistant friendly names ("the kitchen lights",
"desk lamp"), so nothing has to be mapped by hand.

Safety: locks, alarm panels and garage doors/gates are never operated by voice (a TV or a guest can talk too).
LAN presets only call private network addresses and never follow redirects. The token is only sent to the
configured Home Assistant URL.
"""
import difflib
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlparse
from .core import ROOT

CONFIG_PATH = ROOT / "secrets" / "ha.json"
TIMEOUT = 5
REFUSED_DOMAINS = {"lock", "alarm_control_panel"}
REFUSED_COVERS = {"garage", "gate", "door"}
CONTROLLABLE = {"light", "switch", "fan", "cover", "climate", "media_player", "scene", "script", "input_boolean",
                "humidifier", "vacuum"} | REFUSED_DOMAINS  # matched so they can be refused by name
READABLE = CONTROLLABLE | {"sensor", "binary_sensor", "weather"}
ACTIONS = {"on", "off", "toggle", "open", "close", "stop", "set"}
ALIASES = {"turn on": "on", "switch on": "on", "power on": "on", "start": "on", "enable": "on", "activate": "on",
           "turn off": "off", "switch off": "off", "power off": "off", "disable": "off", "deactivate": "off",
           "kill": "off", "shut": "close", "pause": "stop", "set to": "set", "change": "set", "adjust": "set",
           "dim": "dim", "brighten": "brighten"}
# Words that name a kind of device: "the kitchen lights" also matches a light simply called "Kitchen".
KIND_WORDS = {"light": {"light", "lamp", "bulb", "lighting"}, "switch": {"plug", "socket", "outlet", "switch"},
              "fan": {"fan"}, "cover": {"blind", "curtain", "shade", "shutter", "cover"},
              "climate": {"thermostat", "heating", "heater", "ac", "aircon", "air conditioning"},
              "media_player": {"tv", "television", "speaker"}, "vacuum": {"vacuum", "robot"}}
FILLER = {"the", "my", "a", "an", "all", "please", "in", "of", "and"}
GENERIC_KINDS = {"light", "lighting", "switch", "cover", "fan", "thermostat", "heating", "vacuum"}
COLOURS = {"red", "green", "blue", "yellow", "orange", "purple", "pink", "white", "cyan", "magenta", "violet",
           "teal", "turquoise", "lime", "gold", "amber", "indigo", "lavender", "crimson", "coral", "salmon"}
WHITES = {"warm": 2700, "warm white": 2700, "soft white": 3000, "neutral": 4000, "cool": 5500,
          "cool white": 5500, "daylight": 6500}
REFUSAL = "For safety I don't operate locks, alarms or garage doors by voice, sir."
NOT_CONFIGURED = ("Smart home isn't set up yet. Put your Home Assistant address and a long-lived access token in "
                  "secrets/ha.json and I'll take it from there.")


class HomeError(Exception):
    """A failure whose message is safe to speak."""


# ---------------------------------------------------------------------------- config and names
def load_config(path=CONFIG_PATH):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HomeError("secrets/ha.json isn't valid JSON, so I can't reach the smart home.") from exc
    return data if isinstance(data, dict) else {}


def _singular(word):
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "xes", "sses")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def words(text):
    text = re.sub(r"[^\w\s']", " ", str(text).casefold().replace("_", " "))
    return [_singular(w) for w in text.split() if w not in FILLER]


def domain(entity):
    return entity.get("entity_id", "").split(".", 1)[0]


def name(entity):
    attributes = entity.get("attributes") or {}
    return str(attributes.get("friendly_name") or entity.get("entity_id", "").split(".", 1)[-1].replace("_", " "))


def refused(entity):
    attributes = entity.get("attributes") or {}
    return domain(entity) in REFUSED_DOMAINS or (domain(entity) == "cover"
                                                 and attributes.get("device_class") in REFUSED_COVERS)


def _kinds(query):
    joined = " ".join(query)
    return {kind for kind, spoken in KIND_WORDS.items()
            if any(w in query or (" " in w and w in joined) for w in spoken)}


def match(target, states, domains=CONTROLLABLE):
    """The entities the user means, best first. A room or a plural ('the kitchen lights') can match several."""
    query = words(target)
    if not query:
        return []
    candidates = [s for s in states if domain(s) in domains]
    kinds = _kinds(query) & {domain(s) for s in candidates}
    if kinds:
        candidates = [s for s in candidates if domain(s) in kinds]
    kind_words = {_singular(part) for kind in kinds for w in KIND_WORDS[kind] for part in w.split()}
    core = [w for w in query if w not in kind_words]
    if not core:  # only a kind was said: "the lamp" means lamps when there are any, "the lights" means all lights
        specific = set(query) - GENERIC_KINDS
        named = [s for s in candidates if specific & set(words(name(s)))]
        return (named or candidates)[:12]
    exact, contained, fuzzy = [], [], []
    for entity in candidates:
        labels = [words(name(entity)), words(entity.get("entity_id", "").split(".", 1)[-1])]
        # "Kitchen Light" is exactly "the kitchen lamp": compare without the kind words on both sides
        stripped = [[w for w in label if w not in kind_words] or label for label in labels]
        if any(label == query for label in labels) or any(label == core for label in stripped):
            exact.append(entity)
        elif any(set(core) <= set(label) for label in labels):
            contained.append(entity)
        else:
            score = max(difflib.SequenceMatcher(None, " ".join(core), " ".join(label)).ratio()
                        for label in stripped)
            if score >= 0.75:
                fuzzy.append((score, entity))
    if exact:
        return exact[:12]
    if contained:
        return contained[:12]
    fuzzy.sort(key=lambda item: -item[0])
    return [entity for _, entity in fuzzy[:1]]


def spoken_list(names):
    names = list(dict.fromkeys(names))
    if len(names) > 3:
        return f"{len(names)} devices"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _number(value):
    found = re.search(r"-?\d+(?:\.\d+)?", str(value or ""))
    return float(found[0]) if found else None


def normalize_action(action, value=""):
    text = re.sub(r"[^a-z ]", "", str(action or "on").casefold()).strip()
    text = ALIASES.get(text, text)
    if text == "dim":
        return "set", value if _number(value) is not None else "30"
    if text == "brighten":
        return "set", value if _number(value) is not None else "100"
    if text not in ACTIONS:
        if str(value).strip():
            return "set", value
        raise HomeError(f"I don't know how to {action} a device.")
    return text, value


# ---------------------------------------------------------------------------- service planning
def plan(entity, action, value=""):
    """(domain, service, data) for one entity. Raises HomeError for anything refused or unsupported."""
    if refused(entity):
        raise HomeError(REFUSAL)
    kind, label = domain(entity), name(entity)
    data = {"entity_id": entity["entity_id"]}
    number = _number(value)
    toggles = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}
    if kind in ("scene", "script"):
        if action in ("off", "close", "stop"):
            raise HomeError(f"{label} can only be run, not turned off.")
        return kind, "turn_on", data
    if kind == "cover":
        if action == "set":
            if number is None or not 0 <= number <= 100:
                raise HomeError("Give me a position from 0 to 100 percent.")
            return kind, "set_cover_position", {**data, "position": int(number)}
        service = {"on": "open_cover", "open": "open_cover", "off": "close_cover", "close": "close_cover",
                   "stop": "stop_cover", "toggle": "toggle"}[action]
        return kind, service, data
    if kind == "light":
        if action == "set" or (action == "on" and str(value).strip()):
            text = str(value).casefold().strip()
            if number is not None:
                return kind, "turn_on", {**data, "brightness_pct": int(max(1, min(100, number)))}
            if text in WHITES:
                return kind, "turn_on", {**data, "color_temp_kelvin": WHITES[text]}
            if text in COLOURS:
                return kind, "turn_on", {**data, "color_name": "orange" if text == "amber" else text}
            raise HomeError(f"I can set {label} to a brightness percentage, a colour or a white like warm or daylight.")
        if action in toggles:
            return kind, toggles[action], data
    if kind == "climate":
        if action == "set":
            attributes = entity.get("attributes") or {}
            low, high = attributes.get("min_temp", 5), attributes.get("max_temp", 35)
            if number is None or not low <= number <= high:
                raise HomeError(f"The thermostat accepts {low:g} to {high:g} degrees.")
            return kind, "set_temperature", {**data, "temperature": number}
        if action in ("on", "off"):
            return kind, toggles[action], data
    if kind == "fan" and action == "set":
        if number is None or not 0 <= number <= 100:
            raise HomeError("Give me a fan speed from 0 to 100 percent.")
        return kind, "set_percentage", {**data, "percentage": int(number)}
    if kind == "media_player":
        if action == "set":
            if number is None or not 0 <= number <= 100:
                raise HomeError("Give me a volume from 0 to 100.")
            return kind, "volume_set", {**data, "volume_level": round(number / 100, 2)}
        if action == "stop":
            return kind, "media_stop", data
    if kind == "vacuum":
        service = {"on": "start", "off": "return_to_base", "stop": "stop"}.get(action)
        if service:
            return kind, service, data
    if kind in ("switch", "input_boolean", "humidifier", "fan", "media_player") and action in toggles:
        return kind, toggles[action], data
    raise HomeError(f"I can't {action} {label}.")


def expected_state(kind, service):
    if service == "turn_on" and kind in ("light", "switch", "fan", "input_boolean", "humidifier"):
        return {"on"}
    if service == "turn_off" and kind != "climate":
        return {"off"}
    if service == "open_cover":
        return {"open", "opening"}
    if service == "close_cover":
        return {"closed", "closing"}
    return None


# ---------------------------------------------------------------------------- network
def private_url(url, resolver=socket.getaddrinfo):
    """True only for http(s) URLs whose host is on the local network (not loopback, link-local or public)."""
    try:
        parsed = urlparse(str(url))
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        addresses = {ipaddress.ip_address(parsed.hostname)}
    except ValueError:
        try:  # a name like desk-lamp.local is resolved now; the owner wrote it, so re-resolution is trusted
            addresses = {ipaddress.ip_address(info[4][0].split("%", 1)[0])
                         for info in resolver(parsed.hostname, port or 80)}
        except (OSError, ValueError):
            return False
    return bool(addresses) and all(a.is_private and not (a.is_loopback or a.is_link_local or a.is_multicast
                                                         or a.is_unspecified) for a in addresses)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_LAN_OPENER = urllib.request.build_opener(_NoRedirect)


class HomeAssistant:
    def __init__(self, url, token, opener=urllib.request.urlopen):
        url = str(url).rstrip("/")
        if urlparse(url).scheme not in ("http", "https"):
            raise HomeError("The Home Assistant address in secrets/ha.json must start with http:// or https://.")
        self.url, self.token, self.opener = url, str(token), opener
        self._states, self._states_at = None, 0.0

    def call(self, method, path, body=None):
        request = urllib.request.Request(
            self.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with self.opener(request, timeout=TIMEOUT) as response:
                raw = response.read(8_000_000)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise HomeError("Home Assistant rejected the access token in secrets/ha.json.") from exc
            if exc.code == 404:
                raise HomeError("Home Assistant doesn't know that device or action.") from exc
            raise HomeError(f"Home Assistant answered with error {exc.code}.") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise HomeError("I can't reach Home Assistant right now.") from exc
        try:
            return json.loads(raw or b"null")
        except ValueError as exc:
            raise HomeError("Home Assistant sent back something I couldn't read.") from exc

    def states(self, fresh=False):
        if fresh or self._states is None or time.monotonic() - self._states_at > 15:
            value = self.call("GET", "/api/states")
            self._states, self._states_at = (value if isinstance(value, list) else []), time.monotonic()
        return self._states

    def state(self, entity_id):
        value = self.call("GET", "/api/states/" + quote(entity_id, safe="._"))
        return value if isinstance(value, dict) else {}

    def service(self, kind, service, data):
        return self.call("POST", f"/api/services/{quote(kind, safe='_')}/{quote(service, safe='_')}", data)


# ---------------------------------------------------------------------------- controller
class SmartHome:
    """Returns (ok, message, verified, data) tuples; every message is safe to speak."""

    def __init__(self, config=None, client=None, lan_opener=None, resolver=socket.getaddrinfo, sleep=time.sleep,
                 checkpoint=lambda: None):
        config = load_config() if config is None else config
        self.client = client
        if client is None and config.get("url") and config.get("token"):
            self.client = HomeAssistant(config["url"], config["token"])
        self.lan = {str(k): v for k, v in (config.get("lan") or {}).items()}
        self.scenes = {str(k): v for k, v in (config.get("scenes") or {}).items()}
        self.lan_opener = lan_opener or _LAN_OPENER.open
        self.resolver, self.sleep, self.checkpoint = resolver, sleep, checkpoint

    @property
    def configured(self):
        return bool(self.client or self.lan or self.scenes)

    @staticmethod
    def _named(target, names):
        query = words(target)
        if not query:
            return None
        for key in names:
            if words(key) == query:
                return key
        close = difflib.get_close_matches(" ".join(query), {" ".join(words(k)): k for k in names}, n=1, cutoff=0.8)
        return {" ".join(words(k)): k for k in names}[close[0]] if close else None

    def _guard(self, work):
        if not self.configured:
            return False, NOT_CONFIGURED, False, {}
        try:
            return work()
        except HomeError as exc:
            return False, str(exc), False, {}

    # ------------------------------------------------------------------ public API
    def control(self, target, action="on", value=""):
        return self._guard(lambda: self._control(target, action, value))

    def status(self, target=""):
        return self._guard(lambda: self._status(target))

    def scene(self, scene_name):
        return self._guard(lambda: self._scene(scene_name))

    # ------------------------------------------------------------------ work
    def _control(self, target, action, value):
        action, value = normalize_action(action, value)
        preset = self._named(target, self.lan)
        if preset:
            return self._lan(preset, action)
        if self.client is None:
            raise HomeError(f"I don't have a device called {target}.")
        entities = match(target, self.client.states())
        if not entities:
            raise HomeError(f"I couldn't find {target} in Home Assistant.")
        allowed = [e for e in entities if not refused(e)]
        if not allowed:
            raise HomeError(REFUSAL)
        calls = [(entity, plan(entity, action, value)) for entity in allowed]
        for _, (kind, service, data) in calls:
            self.checkpoint()
            self.client.service(kind, service, data)
        verified = self._verify(calls)
        names = spoken_list(name(e) for e in allowed)
        done = {"on": "on", "off": "off", "toggle": "toggled", "open": "opening", "close": "closing",
                "stop": "stopped", "set": f"set to {value}".strip()}[action]
        if action == "set" and _number(value) is not None and domain(allowed[0]) in ("light", "fan", "cover"):
            done = f"set to {_number(value):g} percent"
        elif action == "set" and domain(allowed[0]) == "climate":
            done = f"set to {_number(value):g} degrees"
        plural = len(allowed) > 1 or names.endswith("s")
        if domain(allowed[0]) in ("scene", "script"):
            message = f"{names} is running."
        else:
            message = f"{names} {'are' if plural else 'is'} {done}."
        if len(allowed) < len(entities):
            message += " I left the locks and alarms alone."
        if not verified:
            message = f"I sent that to {names}, but I couldn't confirm the change yet."
        return True, message[0].upper() + message[1:], verified, {"entities": [e["entity_id"] for e in allowed]}

    def _verify(self, calls):
        pending = {data["entity_id"]: expected_state(kind, service) for _, (kind, service, data) in calls}
        pending = {entity: want for entity, want in pending.items() if want}
        for attempt in range(4):
            if not pending:
                return True
            if attempt:
                self.sleep(0.4)
            for entity in list(pending):
                if self.client.state(entity).get("state") in pending[entity]:
                    del pending[entity]
        return not pending

    def _status(self, target):
        if self.client is None:
            if target and self._named(target, self.lan):
                raise HomeError("That device is a simple LAN preset, so I can't read its state.")
            raise HomeError(NOT_CONFIGURED)
        states = self.client.states(fresh=True)
        if not str(target).strip():
            lights = [name(s) for s in states if domain(s) == "light" and s.get("state") == "on"]
            parts = [f"{spoken_list(lights)} {'are' if len(lights) > 1 else 'is'} on" if lights else "all the lights are off"]
            for entity in (s for s in states if domain(s) == "climate"):
                parts.append(self._describe(entity))
            summary = "; ".join(parts) + "."
            return True, summary[0].upper() + summary[1:], True, {}
        entities = match(target, states, READABLE)
        if not entities:
            raise HomeError(f"I couldn't find {target} in Home Assistant.")
        return True, " ".join(self._describe(e) + "." for e in entities[:6]), True, {
            "entities": [e["entity_id"] for e in entities[:6]]}

    @staticmethod
    def _describe(entity):
        attributes, state, label = entity.get("attributes") or {}, str(entity.get("state", "unknown")), name(entity)
        if state in ("unavailable", "unknown"):
            return f"{label} is unavailable"
        kind = domain(entity)
        if kind == "light" and state == "on" and attributes.get("brightness") is not None:
            return f"{label} is on at {round(int(attributes['brightness']) / 2.55)} percent"
        if kind == "climate":
            current, goal = attributes.get("current_temperature"), attributes.get("temperature")
            text = f"{label} is {state}" + (f", set to {goal:g} degrees" if isinstance(goal, (int, float)) else "")
            return text + (f", and it's {current:g} degrees now" if isinstance(current, (int, float)) else "")
        if kind == "cover" and attributes.get("current_position") is not None:
            return f"{label} is {state} at {attributes['current_position']} percent"
        unit = attributes.get("unit_of_measurement")
        if kind == "sensor" and unit:
            return f"{label} is {state} {unit}"
        return f"{label} is {state}"

    def _scene(self, scene_name):
        macro = self._named(scene_name, self.scenes)
        if macro:
            steps = self.scenes[macro]
            steps = steps if isinstance(steps, list) else [steps]
            failures = 0
            for step in steps[:20]:
                self.checkpoint()
                ok = self._step(step)
                failures += not ok
            if failures:
                return False, f"{macro.capitalize()} ran, but {failures} of its steps failed.", False, {}
            return True, f"{macro.capitalize()} is set, sir.", True, {"scene": macro}
        if self.client is None:
            raise HomeError(f"I don't have a scene called {scene_name}.")
        found = match(scene_name, self.client.states(), {"scene", "script"})
        if not found:
            raise HomeError(f"I couldn't find a scene called {scene_name}.")
        kind, service, data = plan(found[0], "on")
        self.client.service(kind, service, data)
        return True, f"{name(found[0])} is set, sir.", True, {"entities": [found[0]["entity_id"]]}

    def _step(self, step):
        try:
            if isinstance(step, str):
                if self.client is None:
                    return False
                entity = next((s for s in self.client.states() if s.get("entity_id") == step), None)
                if entity is None:
                    return False
                self.client.service(*plan(entity, "on"))
                return True
            if isinstance(step, dict) and step.get("lan"):
                key = self._named(step["lan"], self.lan)
                return bool(key) and self._lan(key, normalize_action(step.get("action", "on"))[0])[0]
            if isinstance(step, dict) and step.get("entity") and self.client is not None:
                entity = next((s for s in self.client.states() if s.get("entity_id") == step["entity"]), None)
                if entity is None:
                    return False
                action, value = normalize_action(step.get("action", "on"), step.get("value", ""))
                self.client.service(*plan(entity, action, value))
                return True
        except HomeError:
            return False
        return False

    def _lan(self, preset, action):
        entry = self.lan[preset]
        target = entry.get(action) if isinstance(entry, dict) else None
        if target is None:
            raise HomeError(f"{preset.capitalize()} has no {action} preset.")
        url, method, body = (target, "GET", None) if isinstance(target, str) else (
            target.get("url", ""), str(target.get("method", "GET")).upper(), target.get("body"))
        if method not in ("GET", "POST", "PUT") or not private_url(url, self.resolver):
            raise HomeError(f"The {preset} preset must point at a device on your local network.")
        data = None if body is None else (body if isinstance(body, str) else json.dumps(body)).encode()
        request = urllib.request.Request(url, data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with self.lan_opener(request, timeout=TIMEOUT) as response:
                ok = 200 <= response.status < 300
        except urllib.error.HTTPError:
            ok = False  # includes redirects, which are refused
        except (urllib.error.URLError, OSError) as exc:
            raise HomeError(f"I can't reach the {preset} right now.") from exc
        state = {"open": "open", "close": "closed", "stop": "stopped", "toggle": "toggled"}.get(action, action)
        return ok, f"The {preset} is {state}." if ok else f"The {preset} didn't accept that.", ok, {"preset": preset}
