"""Named countdown timers and alarms (Phase 12). Light module: runtime, standby_commands and brain all use it.

Timers and alarms are kept in reminders.json next to reminders ({"kind": "timer" | "alarm", "label", "seconds"}), so
the awake worker's reminder loop announces them and the standby supervisor wakes for them the way it does for
reminders. Vosk standby transcripts arrive as words ("fifteen minutes", "seven thirty"), so the parsers here read
number words as well as digits.
"""
import re
from datetime import datetime, timedelta

_SMALL = {"zero": 0, "one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
          "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80,
         "ninety": 90}
_UNIT = {"second": 1, "sec": 1, "minute": 60, "min": 60, "hour": 3600, "hr": 3600}
_UNIT_RE = re.compile(r"(second|sec|minute|min|hour|hr)s?")
MAX_SECONDS = 24 * 3600


def _tokens(text):
    return re.findall(r"\d+(?:\.\d+)?|[a-z]+", str(text or "").lower().replace("-", " "))


def number_at(tokens, i):
    """(value, tokens used) for a number starting at tokens[i]: '15', 'fifteen', 'twenty five', 'a hundred and
    twenty'. (None, 0) when there is none. 'a'/'an' count as one only when a unit follows (the caller decides)."""
    if i >= len(tokens):
        return None, 0
    word = tokens[i]
    if word[0].isdigit():
        return float(word), 1
    if word in _TENS:
        if i + 1 < len(tokens) and tokens[i + 1] in _SMALL and 1 <= _SMALL[tokens[i + 1]] <= 9 \
                and tokens[i + 1] not in ("a", "an"):
            return float(_TENS[word] + _SMALL[tokens[i + 1]]), 2
        return float(_TENS[word]), 1
    if word in _SMALL or word == "hundred":
        value, used = (float(_SMALL[word]), 1) if word in _SMALL else (1.0, 0)
        if i + used < len(tokens) and tokens[i + used] == "hundred":
            value, used = value * 100, used + 1
            rest = i + used + (1 if i + used < len(tokens) and tokens[i + used] == "and" else 0)
            more, extra = number_at(tokens, rest)
            if more is not None and more < 100 and tokens[rest] not in ("a", "an"):
                value, used = value + more, rest - i + extra
        return value, used
    return None, 0


def parse_duration(text):
    """Seconds in '15 minutes', 'an hour and a half', 'half an hour', '1 hour 30 minutes', 'ninety seconds'. None
    when no duration is said, or it is longer than a day."""
    tokens, total, found, i = _tokens(text), 0.0, False, 0
    while i < len(tokens):
        if tokens[i] in ("half", "quarter"):
            j = i + 1
            while j < len(tokens) and tokens[j] in ("a", "an", "of"):
                j += 1
            unit = _UNIT_RE.fullmatch(tokens[j]) if j < len(tokens) else None
            if unit:
                total += (0.5 if tokens[i] == "half" else 0.25) * _UNIT[unit.group(1)]
                found, i = True, j + 1
                continue
        value, used = number_at(tokens, i)
        if value is None:
            i += 1
            continue
        j = i + used
        if tokens[j:j + 3] == ["and", "a", "half"]:  # 'one and a half hours'
            value, j = value + 0.5, j + 3
        unit = _UNIT_RE.fullmatch(tokens[j]) if j < len(tokens) else None
        if not unit:
            i += max(used, 1)
            continue
        size = _UNIT[unit.group(1)]
        total, found, i = total + value * size, True, j + 1
        if tokens[i:i + 3] == ["and", "a", "half"]:  # 'an hour and a half'
            total, i = total + size / 2, i + 3
    if not found or not 0 < total <= MAX_SECONDS:
        return None
    return round(total)


_DAYPART = re.compile(r"\b(?:(?P<am>am|a m|in the morning|morning)|(?P<pm>pm|p m|in the afternoon|this afternoon|"
                      r"in the evening|this evening|tonight|at night))\b")


def parse_clock(text, now=None):
    """The next time a spoken clock time comes round: '7:30 am', '7 30', 'seven thirty', '6 pm', 'half past six',
    'quarter to seven', 'noon', '19:00', '7 tomorrow'. None when there is no clock time."""
    now = now or datetime.now()
    exact = re.fullmatch(r"\s*(\d{4})-(\d{2})-(\d{2})[ t](\d{1,2}):(\d{2})(?::\d{2})?\s*", str(text or "").lower())
    if exact:  # the planner may send an ISO date and time
        try:
            moment = datetime(*map(int, exact.groups()))
        except ValueError:
            return None
        return moment if now < moment <= now + timedelta(days=7) else None
    said = re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", str(text or "").lower())  # 'p.m.' -> 'pm'
    tomorrow = bool(re.search(r"\btomorrow\b", said))
    daypart = _DAYPART.search(said)
    said = _DAYPART.sub(" ", said)
    hour = minute = None
    if re.search(r"\bnoon\b|\bmidday\b", said):
        hour, minute, daypart = 12, 0, None
    elif re.search(r"\bmidnight\b", said):
        hour, minute, daypart = 0, 0, None
    match = re.search(r"\b([01]?\d|2[0-3])[:. ]([0-5]\d)\b", said) if hour is None else None
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
    elif hour is None:
        tokens = _tokens(said)
        for i, word in enumerate(tokens):
            relative = word in ("half", "quarter") and i + 2 < len(tokens) and tokens[i + 1] in ("past", "to")
            if relative:
                value, _ = number_at(tokens, i + 2)
                if value is not None and 1 <= value <= 12:
                    offset = 30 if word == "half" else 15
                    hour, minute = (int(value), offset) if tokens[i + 1] == "past" else (int(value) - 1, 60 - offset)
                    break
            value, used = number_at(tokens, i)
            if value is None or word in ("a", "an") or not (value == int(value) and 0 <= value <= 23):
                continue
            following = tokens[i + used] if i + used < len(tokens) else ""
            if _UNIT_RE.fullmatch(following):
                continue  # 'in 20 minutes' is a duration, not a clock time
            hour, minute = int(value), 0
            if following in ("oclock", "o"):
                break
            later, _ = number_at(tokens, i + used)
            if later is not None and 0 <= later <= 59 and following not in ("a", "an"):
                minute = int(later)
            break
    if hour is None or minute is None or not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    if daypart and hour <= 12:
        hour = hour % 12 + (12 if daypart.group("pm") else 0)
        candidates = [hour]
    elif hour == 0 or hour > 12 or daypart is None and hour == 12:
        candidates = [hour]
    else:
        candidates = [hour, hour + 12]  # '7' without am/pm: whichever 7 o'clock comes first
    start = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0) if tomorrow else now
    options = []
    for h in candidates:
        moment = start.replace(hour=h, minute=minute, second=0, microsecond=0)
        if moment <= now:
            moment += timedelta(days=1)
        options.append(moment)
    return min(options)


_FILLER = {"a", "an", "the", "my", "for", "of", "and", "on", "to", "me", "set", "start", "timer", "please",
           "half", "quarter", "minute", "minutes", "min", "mins", "second", "seconds", "sec", "secs", "hour",
           "hours", "hr", "hrs", "in", "at", "with", "called", "named"}


def label_from(text):
    """'15 minute laundry' / 'for the pasta' -> 'laundry' / 'pasta' (at most four words); '' when unnamed."""
    tokens = _tokens(text)
    keep, i = [], 0
    while i < len(tokens):
        value, used = number_at(tokens, i)
        if value is not None and tokens[i] not in ("a", "an"):
            i += used
            continue
        if tokens[i] not in _FILLER:
            keep.append(tokens[i])
        i += 1
    return " ".join(keep[:4])


_POLITE = r"^(?:(?:please|pls|can you|could you|would you|will you|hey|ok|okay|now|just|epsilon|jarvis)\s+)*"
TIMER_SET = [
    re.compile(_POLITE + r"(?:set|start|put on|create|make)(?: me)?(?: up)? (?:a |an |another |the )?(?P<pre>.*?)\s*"
               r"timer(?: (?:for|of|on) (?P<post>.+?))?(?: please)?$"),
    re.compile(_POLITE + r"(?:a |an )?(?P<pre>.+?) timer(?: please)?$"),
    re.compile(_POLITE + r"timer (?:for )?(?P<post>.+?)(?: please)?$"),
]
TIMER_STATUS = re.compile(
    _POLITE + r"(?:how (?:much time|long)(?: is| s| do i have)?(?: left| remaining)?(?: on (?:the |my )?(?P<a>.*?)\s*"
    r"(?:timers?|alarms?))?|(?:what s|whats|what is) (?:left on )?(?:the |my )?(?P<b>.*?)\s*timers?(?: at)?|"
    r"(?:check|status of) (?:the |my )?(?P<c>.*?)\s*timers?|time (?:left|remaining)|(?:any|list(?: my)?|my) "
    r"(?:timers|alarms)(?: running| set)?|(?:when|what time) is (?:my |the )?(?P<d>.*?)\s*alarm(?: set for)?)$")
TIMER_CANCEL = re.compile(
    _POLITE + r"(?:cancel|stop|delete|clear|remove|turn off|dismiss|kill)(?: all)?(?: the| my| of my| of the)?"
    r"(?: all)? ?(?P<label>.*?)\s*(?P<what>timers?|alarms?)$")
ALARM_SET = [
    re.compile(_POLITE + r"(?:set|make|create|put)(?: me)?(?: up)? (?:an? |the |another )?(?P<label>.*?)\s*alarm "
               r"(?P<clock>(?:for|at|to|in) .+)$"),
    re.compile(_POLITE + r"wake me(?: up)? (?P<clock>(?:at|by|around|for|in) .+)$"),
    re.compile(_POLITE + r"(?:an? )?alarm (?P<clock>(?:for|at|in) .+)$"),
]


def _clean(text):
    return " ".join(re.sub(r"[^\w\s:.'-]", " ", str(text or "").lower()).replace("'", " ").split()).strip(" .")


def timer_request(text):
    """'set a 15 minute laundry timer' -> (900, 'laundry'); None when it isn't a timer request with a duration."""
    said = _clean(text)
    for pattern in TIMER_SET:
        match = pattern.fullmatch(said)
        if not match:
            continue
        groups = match.groupdict()
        parts = " ".join(p for p in (groups.get("pre"), groups.get("post")) if p)
        seconds = parse_duration(parts)
        if seconds:
            return seconds, label_from(parts)
    return None


def alarm_request(text, now=None):
    """'wake me up at 6 30 tomorrow' -> (datetime, ''); None when it isn't an alarm request with a clock time."""
    said = _clean(text)
    for pattern in ALARM_SET:
        match = pattern.fullmatch(said)
        if match:
            clock = match.group("clock")
            when = parse_clock(clock, now)
            if when is None and (seconds := parse_duration(clock)):  # 'wake me up in an hour'
                when = (now or datetime.now()) + timedelta(seconds=seconds)
            if when is not None:
                return when, label_from(match.groupdict().get("label") or "")
    return None


def status_request(text):
    return bool(TIMER_STATUS.fullmatch(_clean(text)))


def cancel_request(text):
    """'cancel the laundry timer' -> ('timer', 'laundry'); 'cancel all alarms' -> ('alarm', 'all'); else None."""
    said = _clean(text)
    match = TIMER_CANCEL.fullmatch(said)
    if not match:
        return None
    kind = "alarm" if match.group("what").startswith("alarm") else "timer"
    everything = re.search(r"\ball\b", said) or match.group("what").endswith("s")
    return kind, "all" if everything else label_from(match.group("label"))


def spoken_duration(seconds, rough=False):
    """905 -> '15 minutes' (rough) or '15 minutes 5 seconds'."""
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' * (hours != 1)}")
    if minutes:
        parts.append(f"{minutes} minute{'s' * (minutes != 1)}")
    if secs and not (rough and (hours or minutes >= 5)) or not parts:
        parts.append(f"{secs} second{'s' * (secs != 1)}")
    return " ".join(parts)


def _length(seconds):
    """900 -> '15 minute' (as in 'your 15 minute timer')."""
    return re.sub(r"s\b", "", spoken_duration(seconds))


def clock_text(moment, now=None):
    now = now or datetime.now()
    text = moment.strftime("%I:%M %p").lstrip("0")
    if moment.date() == now.date():
        return text
    return text + (" tomorrow" if moment.date() == (now + timedelta(days=1)).date() else moment.strftime(" on %A"))


def name_of(item):
    label = str(item.get("label") or "").strip()
    if item.get("kind") == "alarm":
        return f"{label} alarm" if label else "alarm"
    return f"{label} timer" if label else f"{_length(item.get('seconds') or 0)} timer"


def announcement(item, now=None):
    """What the worker says when an item falls due."""
    kind = item.get("kind", "reminder")
    if kind == "timer":
        return f"Sir, your {name_of(item)} is done."
    if kind == "alarm":
        moment = datetime.fromtimestamp(float(item.get("trigger_time", 0)))
        label = str(item.get("label") or "").strip()
        return f"Sir, it's {moment.strftime('%I:%M %p').lstrip('0')}." + (f" Time for {label}." if label else
                                                                           " Your alarm.")
    return "Pardon the interruption, sir. A reminder: " + str(item.get("text", ""))


def describe(items, now_ts, now=None):
    """'Your laundry timer has 12 minutes left, and your alarm is set for 7:30 AM tomorrow.'"""
    if not items:
        return "No timers or alarms are running, sir."
    parts = []
    for item in items:
        left = float(item.get("trigger_time", 0)) - now_ts
        if item.get("kind") == "alarm":
            parts.append(f"your {name_of(item)} is set for "
                         f"{clock_text(datetime.fromtimestamp(float(item['trigger_time'])), now)}")
        elif left <= 0:
            parts.append(f"your {name_of(item)} is going off now")
        else:
            parts.append(f"your {name_of(item)} has {spoken_duration(left, rough=True)} left")
    text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return text[0].upper() + text[1:] + ", sir."
