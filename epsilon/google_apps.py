"""Google Calendar, Gmail, Tasks and Contacts for the awake worker.

Sign-in happens once through setup_google.py; the token stays in secrets/ on this PC.
Sending, replying, moving and deleting are confirmation-gated by the agent (see CONFIRM).
"""
import base64
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText
from email.utils import parseaddr
import html
import re
from .agent import Result, CONFIRM_ACTIONS as CONFIRM, GOOGLE_TOOLS as TOOL_NAMES  # noqa: F401
from .core import ROOT

SCOPES = ["https://www.googleapis.com/auth/calendar.events",
          "https://www.googleapis.com/auth/gmail.modify",
          "https://www.googleapis.com/auth/tasks",
          "https://www.googleapis.com/auth/contacts.readonly"]
SECRETS = ROOT / "secrets"
CLIENT_FILE = SECRETS / "google_client.json"
TOKEN_FILE = SECRETS / "google_token.json"

ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
            "eighth": 8, "ninth": 9, "tenth": 10, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class NotConnected(Exception):
    pass


def connected():
    return TOKEN_FILE.is_file()


def credentials(interactive=False):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google.auth.exceptions import RefreshError
    creds = None
    if TOKEN_FILE.is_file():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save(creds)
            return creds
        except RefreshError:
            if not interactive:
                raise NotConnected("Your Google sign-in has expired. Run setup_google.py again to reconnect.")
    if not interactive:
        raise NotConnected("Google isn't connected yet. Run setup_google.py once to sign in.")
    if not CLIENT_FILE.is_file():
        raise NotConnected(f"Missing OAuth client file: {CLIENT_FILE}")
    from google_auth_oauthlib.flow import InstalledAppFlow
    creds = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES).run_local_server(
        port=0, open_browser=True, prompt="consent")
    _save(creds)
    return creds


def _save(creds):
    SECRETS.mkdir(exist_ok=True)
    temporary = TOKEN_FILE.with_suffix(".tmp")
    temporary.write_text(creds.to_json(), encoding="utf-8")
    temporary.replace(TOKEN_FILE)


# ------------------------------------------------------------------ date helpers

def _now():
    return datetime.now().astimezone()


def parse_day(text, today=None):
    """'' / today / tomorrow / weekday / YYYY-MM-DD -> date."""
    today = today or _now().date()
    value = str(text or "").strip().lower()
    if value in ("", "today", "now"):
        return today
    if value == "tomorrow":
        return today + timedelta(days=1)
    if value == "yesterday":
        return today - timedelta(days=1)
    for prefix in ("next ", "this ", "on "):
        value = value.removeprefix(prefix)
    if value in WEEKDAYS:
        ahead = (WEEKDAYS.index(value) - today.weekday()) % 7
        return today + timedelta(days=ahead or 7)
    return date.fromisoformat(value[:10])


def parse_when(text, today=None):
    """'YYYY-MM-DDTHH:MM' / 'YYYY-MM-DD HH:MM' / 'tomorrow 15:00' / 'friday 3pm' -> aware datetime."""
    value = re.sub(r"^(\d{4}-\d{2}-\d{2})t", r"\1 ", str(text or "").strip().lower())
    value = re.sub(r"(?:[+-]\d{2}:?\d{2}|z)$", "", value).strip()  # the model sometimes appends an offset
    match = re.match(r"^(.*?)[ ,]*(?:at )?(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm|a\.m\.|p\.m\.)?$", value)
    if not match:
        raise ValueError(f"I couldn't understand the time {text!r}.")
    day_text, hour, minute, half = match.groups()
    hour, minute = int(hour), int(minute or 0)
    if half and half.startswith("p") and hour < 12:
        hour += 12
    if half and half.startswith("a") and hour == 12:
        hour = 0
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError(f"I couldn't understand the time {text!r}.")
    day = parse_day(day_text.strip(), today)
    return datetime(day.year, day.month, day.day, hour, minute).astimezone()


def spoken_time(moment):
    return moment.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def spoken_day(moment, today=None):
    today = today or _now().date()
    day = moment.date() if isinstance(moment, datetime) else moment
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    return day.strftime("%A, %B ") + str(day.day)


_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?=\W|$)|\b(\d{1,2}):(\d{2})\b|\b(noon|midnight)\b", re.I)
_DAY = re.compile(r"\b(\d{4}-\d{2}-\d{2}|today|tomorrow|yesterday|(?:next |this )?(?:monday|tuesday|wednesday|"
                  r"thursday|friday|saturday|sunday))\b", re.I)


def _mentioned_time(text):
    """(hour, minute) if the text names a clock time ('12pm', '3:30 pm', '15:00', 'noon'), else None."""
    match = _TIME.search(str(text or ""))
    if not match:
        return None
    if match.group(6):
        return (12, 0) if match.group(6).lower() == "noon" else (0, 0)
    if match.group(4):
        return int(match.group(4)) % 24, int(match.group(5))
    hour, minute, half = int(match.group(1)), int(match.group(2) or 0), match.group(3).lower()
    if half.startswith("p") and hour < 12:
        hour += 12
    if half.startswith("a") and hour == 12:
        hour = 0
    return (hour, minute) if hour < 24 and minute < 60 else None


def _mentioned_day(text, today=None):
    match = _DAY.search(str(text or ""))
    if not match:
        return None
    try:
        return parse_day(match.group(1), today)
    except ValueError:
        return None


def move_target(new_start, old_start=None, today=None):
    """New start for a moved event. A bare time ('12pm') keeps the event's own date instead of jumping to today."""
    text = str(new_start or "").strip()
    has_day = bool(_DAY.search(text)) or bool(re.search(r"\d{4}-\d{2}-\d{2}", text))
    if not has_day and isinstance(old_start, datetime):
        clock = _mentioned_time(text)
        if clock is None:
            raise ValueError(f"I couldn't understand the time {text!r}.")
        local = old_start.astimezone()
        return datetime(local.year, local.month, local.day, clock[0], clock[1]).astimezone()
    return parse_when(text, today)


def _event_start(event):
    start = event.get("start", {})
    if "dateTime" in start:
        return datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00")).astimezone(), False
    return date.fromisoformat(start.get("date", _now().date().isoformat())), True


def _sender_name(value):
    """'Alice <a@x.co>' -> Alice; 'noreply@e-soa.convergeict.com' -> convergeict (addresses sound awful)."""
    name, address = parseaddr(value or "")
    if name:
        return name.strip('"')
    local, _, domain = address.partition("@")
    if not domain:
        return address or "an unknown sender"
    if re.fullmatch(r"(?:no-?reply|do-?not-?reply|info|support|notifications?|mailer|news|hello|team|billing|e?statements?)[\w.-]*", local, re.I):
        parts = domain.lower().split(".")
        return parts[-2] if len(parts) >= 2 else domain
    return local


def _body_text(payload):
    """Plain text of a Gmail message payload, preferring text/plain parts."""
    plain, rich = [], []
    def walk(part):
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if data:
            text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
            (plain if mime == "text/plain" else rich if mime == "text/html" else []).append(text)
        for child in part.get("parts", []) or []:
            walk(child)
    walk(payload or {})
    if plain:
        text = "\n".join(plain)
    else:
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", "\n".join(rich))
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def clean_query(query):
    """Gmail only understands double quotes; small models like to write subject:'billing'."""
    query = re.sub(r"'([^']*)'", r'"\1"', str(query or "")).strip()
    return " ".join(query.split())


class GoogleApps:
    """Each public method is an agent tool. `state` is the agent's persisted task context."""

    def __init__(self, state):
        self.state = state
        self._services = {}

    # -------------------------------------------------------------- plumbing
    def _service(self, name, version):
        if name not in self._services:
            import httplib2
            import google_auth_httplib2
            from googleapiclient.discovery import build
            http = google_auth_httplib2.AuthorizedHttp(credentials(), http=httplib2.Http(timeout=20))
            self._services[name] = build(name, version, http=http, cache_discovery=False, static_discovery=True)
        return self._services[name]

    def _pick(self, key, ref, noun):
        listing = self.state.get(key) or []
        if not listing:
            raise LookupError(f"List your {noun}s first so I know which one you mean.")
        value = str(ref or "").strip().lower().removeprefix("the ").removeprefix("number ")
        value = re.sub(r"\s+(?:one|email|message|event|task)$", "", value) if value not in ORDINALS else value
        index = None
        if value.isdigit():
            index = int(value)
        elif value in ORDINALS:
            index = ORDINALS[value]
        elif value in ("last", "latest"):
            index = len(listing)
        if index is not None:
            if 1 <= index <= len(listing):
                return listing[index - 1]
            raise LookupError(f"There are only {len(listing)} {noun}s in the last list.")
        matches = [item for item in listing if value and value in item.get("label", "").lower()]
        if len(matches) != 1:
            raise LookupError(f"Which {noun}? Say its number from the list.")
        return matches[0]

    def _find_event(self, ref):
        """Resolves an event from the last list, 'that'/'it', or by searching the calendar for its words."""
        listing = self.state.get("google_events") or []
        text = str(ref or "").strip().lower()
        pointing = text in ("", "that", "it", "this", "that one", "that event", "the event", "the schedule",
                            "that schedule", "the last one", "the one i just made", "the one you just made")
        if pointing and len(listing) == 1:
            return listing[0]  # "delete that" right after creating or finding a single event
        if pointing and listing:
            raise LookupError("Which one? Say its number from the list.")
        words = [w for w in re.findall(r"[a-z0-9']+", text) if w not in {
            "the", "a", "an", "my", "that", "this", "it", "one", "event", "events", "schedule", "scheduled",
            "meeting", "appointment", "calendar", "thing", "at", "on", "for", "today", "tomorrow", "pm", "am",
            "in", "of", "with", "called", "named", "yesterday", "delete", "remove", "move", "cancel"}
            and w not in WEEKDAYS and not re.fullmatch(r"\d{1,2}(?:pm|am)?|\d{4}|\d{1,2}:\d{2}", w)]
        when_time, when_day = _mentioned_time(text), _mentioned_day(text)

        def fits(start):
            """Hard filter on a time or day the user mentioned ('the 12pm one', 'today's')."""
            try:
                moment = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
            except ValueError:
                return when_time is None and when_day is None
            if when_day is not None and moment.date() != when_day:
                return False
            if when_time is not None and (getattr(moment, "hour", None), getattr(moment, "minute", None)) != when_time:
                return False
            return True

        if listing:
            try:
                return self._pick("google_events", ref, "event")
            except LookupError:
                pass
            # Word overlap with what was just listed/created ("game time" vs "Game time at 3pm today"),
            # limited to events at the time/day the user mentioned.
            candidates = [item for item in listing if fits(item.get("start", ""))]
            scored = [(sum(w in item["label"].lower() for w in words), item) for item in candidates]
            best = max((s for s, _ in scored), default=0)
            winners = [item for s, item in scored if best and s == best]
            if len(winners) == 1:
                return winners[0]
            if not words and len(candidates) == 1 and (when_time or when_day or pointing):
                return candidates[0]
            if pointing and not (when_time or when_day) and len(listing) == 1:
                return listing[-1]
        begin = _now() - timedelta(days=1)
        api = self._service("calendar", "v3").events()
        found = api.list(calendarId="primary", timeMin=begin.isoformat(), timeMax=(begin + timedelta(days=61)).isoformat(),
                         singleEvents=True, orderBy="startTime", maxResults=50).execute().get("items", [])
        found = [e for e in found if fits(e.get("start", {}).get("dateTime") or e.get("start", {}).get("date", ""))]
        def score(event):
            title = (event.get("summary") or "").lower()
            return sum(w in title for w in words)
        best = max((score(e) for e in found), default=0)
        matches = [e for e in found if words and score(e) == best and best > 0]
        if not matches and not words and (when_time or when_day):
            matches = found  # "delete the 12pm one today": the time/day alone identifies it
        if not matches:
            raise LookupError("I couldn't find that event in your calendar. What's it called?")
        self.state["google_events"] = [{"id": e["id"], "label": e.get("summary") or "Untitled event",
                                        "start": str(_event_start(e)[0])} for e in matches[:5]]
        if len(matches) > 1:
            options = ". ".join(f"{i}: {e['label']} {spoken_day(datetime.fromisoformat(e['start'])) if 'T' in e['start'] or ' ' in e['start'] else ''}".strip()
                                for i, e in enumerate(self.state["google_events"], 1))
            raise LookupError(f"Which one? {options}.")
        return self.state["google_events"][0]

    def _run(self, fn):
        try:
            return fn()
        except NotConnected as exc:
            return Result(False, str(exc))
        except LookupError as exc:
            return Result(False, str(exc), data={"clarification": True})
        except ValueError as exc:
            return Result(False, str(exc), data={"clarification": True})
        except Exception as exc:
            reason = getattr(getattr(exc, "resp", None), "status", None)
            return Result(False, f"Google returned an error{f' ({reason})' if reason else ''}: {str(exc)[:160]}")

    def _recipient(self, to):
        to = str(to or "").strip()
        name, address = parseaddr(to)
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address or ""):
            return address, name
        people = self._service("people", "v1").people()
        people.searchContacts(query="", readMask="names,emailAddresses").execute()  # documented cache warm-up
        found = people.searchContacts(query=to, readMask="names,emailAddresses", pageSize=5).execute()
        options = []
        for result in found.get("results", []):
            person = result.get("person", {})
            emails = [e.get("value") for e in person.get("emailAddresses", []) if e.get("value")]
            names = [n.get("displayName") for n in person.get("names", []) if n.get("displayName")]
            if emails:
                options.append((emails[0], names[0] if names else emails[0]))
        exact = [o for o in options if o[1].lower() == to.lower()]
        if len(exact) == 1 or len(options) == 1:
            return (exact or options)[0]
        if not options:
            raise LookupError(f"I couldn't find an email address for {to}. What's their address?")
        raise LookupError("Which one: " + ", ".join(f"{n} at {e}" for e, n in options[:3]) + "?")

    # -------------------------------------------------------------- calendar
    def calendar_events(self, start_date: str = "", days: int = 1):
        """List calendar events. start_date is YYYY-MM-DD, today, tomorrow or a weekday (empty = today); days = how many days."""
        def run():
            first = parse_day(start_date)
            span = max(1, min(int(days or 1), 31))
            begin = datetime(first.year, first.month, first.day).astimezone()
            end = begin + timedelta(days=span)
            items = self._service("calendar", "v3").events().list(
                calendarId="primary", timeMin=begin.isoformat(), timeMax=end.isoformat(),
                singleEvents=True, orderBy="startTime", maxResults=15).execute().get("items", [])
            listing, spoken = [], []
            for i, event in enumerate(items, 1):
                start, all_day = _event_start(event)
                title = event.get("summary") or "Untitled event"
                when = "all day" if all_day else f"at {spoken_time(start)}"
                if span > 1:
                    when = f"{spoken_day(start)} {when}"
                listing.append({"id": event["id"], "label": title, "start": str(start)})
                spoken.append(f"{i}: {title} {when}")
            self.state["google_events"] = listing
            period = spoken_day(first) if span == 1 else f"the {span} days from {spoken_day(first)}"
            if not items:
                return Result(True, f"Your calendar is clear for {period}.", True, {"events": []})
            count = f"{len(items)} event{'s' if len(items) != 1 else ''}"
            return Result(True, f"You have {count} {'for' if span > 1 else ''} {period}: ".replace("  ", " ")
                          + ". ".join(spoken) + ".", True, {"events": listing})
        return self._run(run)

    def calendar_add_event(self, title: str, start: str, duration_minutes: int = 60, location: str = "",
                           all_day: bool = False):
        """Create a calendar event. title is just the name (no date/time words); start is YYYY-MM-DDTHH:MM local time (or YYYY-MM-DD when all_day)."""
        def run():
            body = {"summary": title.strip() or "Event"}
            if location:
                body["location"] = location
            if all_day:
                day = parse_day(start.split("T")[0].split(" ")[0])
                body["start"] = {"date": day.isoformat()}
                body["end"] = {"date": (day + timedelta(days=1)).isoformat()}
                when = f"{spoken_day(day)}, all day"
            else:
                begin = parse_when(start)
                minutes = max(5, min(int(duration_minutes or 60), 24 * 60))
                body["start"] = {"dateTime": begin.isoformat()}
                body["end"] = {"dateTime": (begin + timedelta(minutes=minutes)).isoformat()}
                when = f"{spoken_day(begin)} at {spoken_time(begin)}"
            created = self._service("calendar", "v3").events().insert(calendarId="primary", body=body).execute()
            ok = bool(created.get("id"))
            if ok:  # so "delete that" / "move it to 5" right afterwards needs no listing
                self.state["google_events"] = [{"id": created["id"], "label": body["summary"],
                                                "start": body["start"].get("dateTime") or body["start"].get("date")}]
            return Result(ok, f"Added {body['summary']} to your calendar for {when}." if ok
                          else "Google didn't confirm the new event.", ok, {"event_id": created.get("id", "")})
        return self._run(run)

    def calendar_move_event(self, event: str, new_start: str):
        """Move an event (number from the last list, its title words, or 'that' for the one just mentioned) to a new start."""
        def run():
            chosen = self._find_event(event)
            api = self._service("calendar", "v3").events()
            current = api.get(calendarId="primary", eventId=chosen["id"]).execute()
            old_start, all_day = _event_start(current)
            if all_day:
                raise ValueError("Moving all-day events isn't supported yet.")
            old_end = datetime.fromisoformat(current["end"]["dateTime"].replace("Z", "+00:00"))
            begin = move_target(new_start, old_start)
            patch = {"start": {"dateTime": begin.isoformat()},
                     "end": {"dateTime": (begin + (old_end - old_start)).isoformat()}}
            api.patch(calendarId="primary", eventId=chosen["id"], body=patch).execute()
            return Result(True, f"Moved {chosen['label']} to {spoken_day(begin)} at {spoken_time(begin)}.", True)
        return self._run(run)

    def calendar_delete_event(self, event: str):
        """Delete an event (number from the last list, its title words, or 'that' for the one just mentioned)."""
        def run():
            chosen = self._find_event(event)
            self._service("calendar", "v3").events().delete(calendarId="primary", eventId=chosen["id"]).execute()
            self.state["google_events"] = [e for e in self.state.get("google_events", []) if e["id"] != chosen["id"]]
            return Result(True, f"Deleted {chosen['label']} from your calendar.", True)
        return self._run(run)

    # -------------------------------------------------------------- gmail
    def gmail_inbox(self, query: str = "is:unread in:inbox", max_results: int = 5):
        """List NEW/unread inbox emails (default). To find a specific email, use gmail_search instead."""
        def run():
            effective = query or "is:unread in:inbox"
            return self._list_messages(effective, max_results, unread_listing="is:unread" in effective)
        return self._run(run)

    def gmail_search(self, keywords: str, max_results: int = 5):
        """Find specific emails in ALL mail, read or unread, by plain keywords (e.g. 'Converge billing statement') or a Gmail query."""
        def run():
            query = clean_query(keywords)
            if not query:
                # "Check my email" with nothing to search for means: what's new in the inbox.
                return self._list_messages("is:unread in:inbox", max_results, unread_listing=True)
            result = self._list_messages(query, max_results)
            if not result.data.get("messages"):
                loose = re.sub(r"\b(?:is:\w+|in:\w+|label:\S+|has:\w+)\s*", "", query)
                loose = re.sub(r"\b(?:from|to|subject):", "", loose).replace('"', " ")
                loose = " ".join(loose.split())
                if loose and loose != query:
                    result = self._list_messages(loose, max_results)
            if not result.data.get("messages"):
                return Result(True, f"I couldn't find any emails matching {keywords.strip()}.", True, {"messages": []})
            return result
        return self._run(run)

    def _list_messages(self, query, max_results, unread_listing=False):
        query = clean_query(query)
        api = self._service("gmail", "v1").users().messages()
        refs = api.list(userId="me", q=query, maxResults=max(1, min(int(max_results or 5), 10))
                        ).execute().get("messages", [])
        listing, spoken = [], []
        for i, ref in enumerate(refs, 1):
            message = api.get(userId="me", id=ref["id"], format="metadata",
                              metadataHeaders=["From", "Subject", "Date"]).execute()
            headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
            sender = _sender_name(headers.get("from"))
            subject = headers.get("subject") or "no subject"
            listing.append({"id": ref["id"], "thread": message.get("threadId", ""),
                            "label": f"{sender} {subject}", "from": sender, "subject": subject,
                            "snippet": html.unescape(message.get("snippet", ""))[:200]})
            spoken.append(f"{i}: from {sender}, {subject}")
        if listing or unread_listing:
            self.state["google_messages"] = listing
        if not refs:
            plain = query.strip() in ("is:unread in:inbox", "in:inbox is:unread", "is:unread")
            return Result(True, "You have no unread emails." if plain else "No emails match that.", True,
                          {"messages": []})
        noun = "unread email" if "is:unread" in query else "email"
        return Result(True, f"{len(refs)} {noun}{'s' if len(refs) != 1 else ''}. " + ". ".join(spoken) + ".",
                      True, {"messages": listing})

    def gmail_read(self, message: str):
        """Read an email from the last email list (by number, sender or subject)."""
        def run():
            chosen = self._pick("google_messages", message, "email")
            full = self._service("gmail", "v1").users().messages().get(userId="me", id=chosen["id"],
                                                                         format="full").execute()
            body = _body_text(full.get("payload"))[:4000]
            preview = re.sub(r"\s+", " ", body)[:500]
            return Result(True, f"From {chosen['from']}, {chosen['subject']}. {preview}", True,
                          {"from": chosen["from"], "subject": chosen["subject"], "text": body})
        return self._run(run)

    def _mime(self, to, subject, body, thread=None, reply_to=None):
        address, _ = self._recipient(to)
        mime = MIMEText(body, "plain", "utf-8")
        mime["To"], mime["Subject"] = address, subject
        if reply_to:
            mime["In-Reply-To"] = mime["References"] = reply_to
        raw = {"raw": base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")}
        if thread:
            raw["threadId"] = thread
        return raw, address

    def gmail_draft(self, to: str, subject: str, body: str):
        """Save an email draft (not sent). 'to' is an email address or a contact name."""
        def run():
            raw, address = self._mime(to, subject, body)
            draft = self._service("gmail", "v1").users().drafts().create(userId="me", body={"message": raw}).execute()
            ok = bool(draft.get("id"))
            return Result(ok, f"Saved a draft to {address} about {subject}." if ok else "Gmail didn't confirm the draft.", ok)
        return self._run(run)

    def gmail_send(self, to: str, subject: str, body: str):
        """Send an email now. 'to' is an email address or a contact name. Requires spoken confirmation."""
        def run():
            raw, address = self._mime(to, subject, body)
            sent = self._service("gmail", "v1").users().messages().send(userId="me", body=raw).execute()
            ok = bool(sent.get("id"))
            return Result(ok, f"Sent your email to {address}." if ok else "Gmail didn't confirm sending.", ok)
        return self._run(run)

    def gmail_reply(self, message: str, body: str):
        """Reply to an email from the last email list. Requires spoken confirmation."""
        def run():
            chosen = self._pick("google_messages", message, "email")
            api = self._service("gmail", "v1").users().messages()
            original = api.get(userId="me", id=chosen["id"], format="metadata",
                               metadataHeaders=["From", "Reply-To", "Subject", "Message-ID"]).execute()
            headers = {h["name"].lower(): h["value"] for h in original.get("payload", {}).get("headers", [])}
            subject = headers.get("subject", "")
            subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
            raw, address = self._mime(headers.get("reply-to") or headers.get("from", ""), subject, body,
                                      original.get("threadId"), headers.get("message-id"))
            sent = api.send(userId="me", body=raw).execute()
            ok = bool(sent.get("id"))
            return Result(ok, f"Replied to {chosen['from']}." if ok else "Gmail didn't confirm the reply.", ok)
        return self._run(run)

    def gmail_archive(self, message: str):
        """Archive an email from the last email list (removes it from the inbox; it stays in All Mail)."""
        def run():
            chosen = self._pick("google_messages", message, "email")
            self._service("gmail", "v1").users().messages().modify(
                userId="me", id=chosen["id"], body={"removeLabelIds": ["INBOX", "UNREAD"]}).execute()
            return Result(True, f"Archived the email from {chosen['from']}.", True)
        return self._run(run)

    # -------------------------------------------------------------- read-only helpers (briefings, watchers)
    # Not planner tools: only names listed in agent.DOMAINS are offered to the model.
    def unread_count(self, limit=20):
        """Unread inbox messages (capped at limit). Raises NotConnected when Google isn't set up."""
        refs = self._service("gmail", "v1").users().messages().list(
            userId="me", q="is:unread in:inbox", maxResults=limit).execute().get("messages", [])
        return len(refs)

    def messages_after(self, query, after, limit=5):
        """[{id, from, subject}] matching a Gmail query and newer than epoch seconds `after`."""
        api = self._service("gmail", "v1").users().messages()
        q = f"{clean_query(query)} after:{int(after)}".strip()
        found = []
        for ref in api.list(userId="me", q=q, maxResults=limit).execute().get("messages", []):
            message = api.get(userId="me", id=ref["id"], format="metadata",
                              metadataHeaders=["From", "Subject"]).execute()
            headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
            found.append({"id": ref["id"], "from": _sender_name(headers.get("from")),
                          "subject": headers.get("subject") or "no subject"})
        return found

    # -------------------------------------------------------------- tasks
    def tasks_list(self):
        """List open Google Tasks in the default list."""
        def run():
            items = self._service("tasks", "v1").tasks().list(tasklist="@default", showCompleted=False,
                                                              maxResults=15).execute().get("items", [])
            items = [t for t in items if t.get("title")]
            self.state["google_tasks"] = [{"id": t["id"], "label": t["title"]} for t in items]
            if not items:
                return Result(True, "You have no open tasks.", True)
            return Result(True, f"{len(items)} open task{'s' if len(items) != 1 else ''}: "
                          + ". ".join(f"{i}: {t['title']}" for i, t in enumerate(items, 1)) + ".", True)
        return self._run(run)

    def tasks_add(self, title: str, due_date: str = ""):
        """Add a Google Task. due_date is optional: YYYY-MM-DD, today, tomorrow or a weekday."""
        def run():
            body = {"title": title.strip()}
            when = ""
            if due_date:
                day = parse_day(due_date)
                body["due"] = f"{day.isoformat()}T00:00:00.000Z"
                when = f", due {spoken_day(day)}"
            created = self._service("tasks", "v1").tasks().insert(tasklist="@default", body=body).execute()
            ok = bool(created.get("id"))
            return Result(ok, f"Added the task {body['title']}{when}." if ok else "Google didn't confirm the task.", ok)
        return self._run(run)

    def tasks_complete(self, task: str):
        """Mark a task from the last task list (number or title) as done."""
        def run():
            chosen = self._pick("google_tasks", task, "task")
            self._service("tasks", "v1").tasks().patch(tasklist="@default", task=chosen["id"],
                                                       body={"status": "completed"}).execute()
            return Result(True, f"Marked {chosen['label']} as done.", True)
        return self._run(run)

    # -------------------------------------------------------------- confirmation previews
    def preview(self, name, args):
        """What Epsilon says before a confirmation-gated action. Raises for unresolved targets."""
        if name == "gmail_send":
            address, _ = self._recipient(args.get("to"))
            body = re.sub(r"\s+", " ", args.get("body", ""))
            return (f"I'll email {address}, subject {args.get('subject') or 'none'}, saying: "
                    f"{body[:160]}{'...' if len(body) > 160 else ''}. Say confirm to send.")
        if name == "gmail_reply":
            chosen = self._pick("google_messages", args.get("message"), "email")
            body = re.sub(r"\s+", " ", args.get("body", ""))
            return f"I'll reply to {chosen['from']} saying: {body[:160]}. Say confirm to send."
        if name == "calendar_move_event":
            chosen = self._find_event(args.get("event"))
            try:
                old = datetime.fromisoformat(str(chosen.get("start", "")).replace("Z", "+00:00"))
            except ValueError:
                old = None
            begin = move_target(args.get("new_start"), old)
            frm = f" from {spoken_day(old)} at {spoken_time(old)}" if isinstance(old, datetime) else ""
            return f"Move {chosen['label']}{frm} to {spoken_day(begin)} at {spoken_time(begin)}? Say confirm."
        if name == "calendar_delete_event":
            chosen = self._find_event(args.get("event"))
            return f"Delete {chosen['label']} from your calendar? Say confirm."
        return "Say confirm to continue."
