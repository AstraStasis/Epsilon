"""Group mode: several people (in the room or on a call) may speak; Epsilon answers only when addressed."""
from collections import deque
import re
import time

GROUP_ON = re.compile(r"\b(?:enable|turn on|start|switch to|activate|enter|go to|go into)\s+group\s*(?:mode|ode|old|hold)\b|"
                      r"\bgroup\s*(?:mode|ode|old|hold)\s+on\b|^group\s*(?:mode|ode)$|\bi'?m with (?:my |some )?friends\b|\bwe(?:'re| are) in a group\b", re.I)
GROUP_OFF = re.compile(r"\b(?:disable|turn off|stop|end|exit|leave|quit)\s+group\s*(?:mode|ode|old|hold)\b|\bgroup\s*(?:mode|ode|old|hold)\s+off\b|"
                       r"\bsolo mode\b|\bit'?s just me(?: now)?\b|\bjust me now\b", re.I)
CALL_ON = re.compile(r"\b(?:join|listen to|listen in(?: on)?|hear|tune into|tune in to)\s+(?:the |my |our |this )?"
                     r"(?:discord(?: call)?|call|voice chat|vc|voice channel|meeting)\b", re.I)
CALL_OFF = re.compile(r"\b(?:leave|stop listening to|stop hearing|exit|mute|disconnect from)\s+(?:the |my |our |this )?"
                      r"(?:discord(?: call)?|call|voice chat|vc|voice channel|meeting)\b|\bstop listening to (?:them|my friends)\b", re.I)


def parse_command(text):
    """Returns ("group"|"call", bool) for a mode toggle, else None. Off wins over on."""
    plain = re.sub(r"[^\w\s]", "", text.lower()).strip()
    plain = re.sub(r"^(?:hey )?(?:jarvis|epsilon) ", "", plain)
    if plain in {"listen passively", "passive mode on", "passive listening on"}:
        return ("passive", True)
    if plain in {"stop listening passively", "passive mode off", "passive listening off", "normal conversation"}:
        return ("passive", False)
    if CALL_OFF.search(text):
        return ("call", False)
    if CALL_ON.search(text):
        return ("call", True)
    if GROUP_OFF.search(text):
        return ("group", False)
    if GROUP_ON.search(text):
        return ("group", True)
    return None


class Room:
    """Rolling transcript of everyone heard, plus the rule for when Epsilon should answer."""

    def __init__(self, names=("epsilon", "jarvis"), followup_seconds=6.0):
        self.names = tuple(n.lower() for n in names)
        self.followup_seconds = followup_seconds
        self.enabled = False
        self.passive = False
        self.ambient_lines = deque(maxlen=14)
        self.call = False
        self.lines = deque(maxlen=40)
        self.last_reply_at = 0.0
        self._name_re = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, self.names)), re.I)

    def add(self, source, text, now=None):
        self.lines.append((now or time.time(), source, text.strip()))

    def mentions_name(self, text):
        return bool(self._name_re.search(text))

    def addressed(self, text, source="mic", now=None):
        """In solo mode everything is for Epsilon. In group mode it needs its name, or
        a quick follow-up from the local microphone right after Epsilon replied."""
        if not self.enabled:
            return True
        if self.mentions_name(text):
            return True
        now = time.monotonic() if now is None else now
        return source == "mic" and self.last_reply_at and now - self.last_reply_at <= self.followup_seconds

    def transcript(self, count=14):
        label = {"mic": "Room", "call": "Call", "epsilon": "Epsilon"}
        return "\n".join(f"{label.get(source, source)}: {text}" for _, source, text in list(self.lines)[-count:])

    def strip_name(self, text):
        """'hey epsilon, what time is it' -> 'what time is it'; a name mid-sentence is kept."""
        return re.sub(r"^\s*(?:(?:hey|ok|okay|yo|so)\s+)?(?:%s)\b[\s,.:!?-]*" % "|".join(map(re.escape, self.names)),
                      "", text, flags=re.I).strip()
