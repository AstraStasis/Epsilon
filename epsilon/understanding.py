"""Conversation understanding: what the user means *in context*, before anything is routed or executed.

One small constrained model call reads the latest utterance together with what Epsilon just said or offered,
the recent conversation and a live snapshot of the PC (time, foreground and open apps, what is playing, what
was last seen on screen, recent action outcomes). It returns:

    request - the utterance rewritten as a standalone sentence (references and misheard names resolved)
    act     - request / question / statement / correction / assent / decline / fragment / smalltalk
    route   - tool / state / facts / memory / chat / ignore
    clear   - False when an essential word is unintelligible

Everything here is read-only. The snapshot is observed state with provenance, not model output.
"""
from datetime import datetime
import json
import re
import time

ROUTES = ("tool", "state", "facts", "memory", "chat", "ignore")
ACTS = ("request", "question", "statement", "correction", "assent", "decline", "fragment", "smalltalk")
SCHEMA = {"type": "object", "properties": {
    "request": {"type": "string", "maxLength": 180},
    "act": {"enum": list(ACTS)},
    "route": {"enum": list(ROUTES)},
    "clear": {"type": "boolean"}},
    "required": ["request", "act", "route", "clear"], "additionalProperties": False}

PROMPT = (
    "You are the understanding step of Epsilon, a voice assistant on the user's Windows PC. Read the LAST user "
    "message in context and reply with JSON.\n"
    "request: the message as one clear standalone sentence in the user's voice. When it is already clear, keep "
    "their wording and change nothing; never add an action they did not ask for. Resolve it/that/this/"
    "her/the music/the browser/try again from the conversation, what Epsilon just said and the live situation. "
    "Fix speech-recognition errors only with names that exist in the situation or conversation (an app name that "
    "sounds like an open app is that app; 'Boss the music' while music plays is 'Pause the music'). Never add a "
    "name, title or detail that is not in the message or the context. If Epsilon offered something and the user "
    "agrees, the request is that offer.\n"
    "act: request (asks Epsilon to do something), question (asks for information), statement (tells Epsilon "
    "something: an observation, feeling or opinion), correction (Epsilon misunderstood or got it wrong), assent, "
    "decline, fragment (unfinished, filler or unintelligible), smalltalk.\n"
    "route: tool = do something on the PC or read private data (apps, windows, browser, media control, volume, "
    "files, documents, email, calendar, tasks, reminders, looking at or reading the screen, clicking); "
    "state = answer from the live situation without doing anything (time, date, day, what is playing, which "
    "apps are open, what Epsilon just did, and what Epsilon saw in last_screen_look); facts = a question about "
    "the outside world that needs checked sources (people, songs, shows, history, places, numbers, news, "
    "holidays); memory = about the user or earlier conversations (their preferences, what they told Epsilon, "
    "summarising or recalling what was discussed before - never questions about Epsilon itself); chat = "
    "conversation, questions about Epsilon itself ('what can you do', 'who are you', 'introduce yourself'), "
    "opinions, advice, feelings, jokes, and statements or complaints that ask for nothing new; "
    "ignore = fragment, noise or an unfinished thought.\n"
    "Indirect requests ARE requests (tool): complaints about the room or the PC ('it's way too quiet in here' = "
    "raise the volume, 'my eyes hurt from this glare' = lower brightness, 'make it a bit bigger' = zoom in on the "
    "foreground window), questions about their messages "
    "('did anyone get back to me' = check email), schedule ('what have I got later' = calendar), messaging "
    "someone ('let my boss know I'm late' = email) and anything on the screen ('what does this error mean'). "
    "Calendar, email and the screen are tool, never state. But questions about the characters, plot, cast, "
    "creator or history of a show, film, song or game that is on screen are facts: take the title from the "
    "screen and put it in the request. A report about how a task went is not a "
    "command: 'it is minimized', 'we hit a paywall', 'that is wrong, the browser is open' are chat unless "
    "they also ask for something. A correction that restates the wish ('no, I meant "
    "search it in the browser') takes the route of the corrected request. Yes or go ahead with no pending offer "
    "is chat. clear=false only if an essential word is garbled beyond repair.")

# Compact worked examples taken from real failures in the owner's logs.
EXAMPLES = [
    ({"situation": {"now": "Thursday 3 December 2026, 9:18 AM"}, "user": "How about the day? What day is it right now?"},
     {"request": "What day is it today?", "act": "question", "route": "state", "clear": True}),
    ({"situation": {"playing": "Clair de Lune by Claude Debussy (Media Player, playing)"}, "user": "Boss, the music."},
     {"request": "Pause the music.", "act": "request", "route": "tool", "clear": True}),
    ({"epsilon_said": "I only have the search results open. Shall I open the first result and read it?",
      "user": "Yes, go ahead."},
     {"request": "Open the first search result and read it.", "act": "assent", "route": "tool", "clear": True}),
    ({"epsilon_said": "Clicked the article.", "user": "Oh, it looks like we hit a paywall and we can't read the whole article."},
     {"request": "The article is behind a paywall, so we can't read all of it.", "act": "statement", "route": "chat", "clear": True}),
    ({"situation": {"open_apps": ["Discord (minimized)", "Firefox"]}, "epsilon_said": "Discord is already open.",
      "user": "No, it's currently minimized, could you pull it up?"},
     {"request": "Bring the minimized Discord window to the front.", "act": "correction", "route": "tool", "clear": True}),
    ({"situation": {"foreground": "Firefox - News", "open_apps": ["Firefox", "Discord"]},
      "user": "Search something on the fire fogs."},
     {"request": "Search for something in the Firefox browser.", "act": "request", "route": "tool", "clear": True}),
    ({"situation": {"open_apps": ["Firefox", "Discord (minimized)"], "foreground": "Word - Notes"},
      "user": "No, pull up my this cord."},
     {"request": "Bring Discord to the front.", "act": "correction", "route": "tool", "clear": True}),
    ({"situation": {"last_screen_look": {"minutes_ago": 1, "seen": "A GitHub page for a repository named Epsilon."}},
      "user": "Could you describe that repository from the screenshot?"},
     {"request": "Describe the Epsilon repository page you saw on my screen.", "act": "question", "route": "state", "clear": True}),
    ({"user": "Can you summarize what we talked about earlier?"},
     {"request": "Summarize what we talked about earlier.", "act": "request", "route": "memory", "clear": True}),
    ({"user": "ugh it's way too quiet in here"},
     {"request": "Turn the volume up.", "act": "request", "route": "tool", "clear": True}),
    ({"user": "did anyone get back to me?"},
     {"request": "Check my inbox for new unread emails.", "act": "question", "route": "tool", "clear": True}),
    ({"situation": {"foreground": "VS Code - main.py"}, "user": "what does this error mean"},
     {"request": "Look at the error on my screen and explain what it means.", "act": "question", "route": "tool", "clear": True}),
    ({"conversation": ["User: Do you know Adele?", "Epsilon: Adele is an English singer."],
      "user": "Name one of her famous songs."},
     {"request": "Name one of Adele's famous songs.", "act": "question", "route": "facts", "clear": True}),
    ({"conversation": ["User: Do you know Mercury?", "Epsilon: Mercury is the closest planet to the Sun."],
      "user": "No, I meant Freddie Mercury, the singer."},
     {"request": "Do you know Freddie Mercury, the singer?", "act": "correction", "route": "facts", "clear": True}),
    ({"situation": {"last_screen_look": {"minutes_ago": 2, "seen": "The film Inception is playing in a browser."}},
      "user": "Who is the main character in that film? Describe him."},
     {"request": "Who is the main character in the film Inception, and what is he like?", "act": "question",
      "route": "facts", "clear": True}),
    ({"user": "Who wrote the song Yesterday?"},
     {"request": "Who wrote the song Yesterday?", "act": "question", "route": "facts", "clear": True}),
    ({"user": "And who is my favorite artist? Did I say that?"},
     {"request": "Who is my favorite artist?", "act": "question", "route": "memory", "clear": True}),
    ({"situation": {"playing": "Clair de Lune by Claude Debussy (Media Player, playing)"},
      "user": "Could you identify what music is playing right now?"},
     {"request": "What song is playing right now?", "act": "question", "route": "state", "clear": True}),
    ({"user": "Yes, go ahead."}, {"request": "Yes.", "act": "assent", "route": "chat", "clear": True}),
    ({"user": "D"}, {"request": "", "act": "fragment", "route": "ignore", "clear": False}),
]

ASSENT = re.compile(r"(?:(?:ok|okay|alright|all right|yes|yeah|yep|yup|sure|please|go ahead|do it|do that|"
                    r"sounds good|why not|absolutely|of course|go for it|please do|lets do it|yes please)\s*)+")
DECLINE = re.compile(r"(?:(?:no|nope|nah|no thanks|no thank you|not now|never mind|nevermind|dont|forget it|"
                     r"thats okay|its fine|thats fine)\s*)+")
OFFER = re.compile(r"(?:shall i|should i|would you like me to|do you want me to|want me to|may i|can i)\s+"
                   r"([^?]{3,160})\?", re.I)
FILLER = {"um", "uh", "erm", "hmm", "hm", "so", "okay", "ok", "well", "alright", "and", "but", "by the way",
          "okay well", "okay so", "right", "yeah so", "so yeah", "like", "i mean", "anyway"}


def phonetic(text):
    """Rough consonant skeleton that survives speech-recognition mangling:
    'Oprah Jicks', 'OperaJax', 'Opera GX' -> 'prgx'; 'this cord' / 'Discord' -> 'tskrd' / 'dskrd'."""
    s = re.sub(r"[^a-z]", "", str(text or "").lower())
    for a, b in (("ph", "f"), ("ck", "k"), ("ks", "x"), ("cs", "x"), ("gs", "x"), ("j", "g"), ("c", "k"),
                 ("q", "k"), ("z", "s")):
        s = s.replace(a, b)
    s = re.sub(r"[aeiouhwy]", "", s)
    return re.sub(r"(.)\1+", r"\1", s)


def sounds_like(text, names, threshold=0.8):
    """[(heard phrase, app name)] for words in the utterance that sound like an open app's name."""
    from difflib import SequenceMatcher
    words = re.findall(r"[a-zA-Z]+", str(text or ""))
    found = []
    for name in names:
        target = phonetic(name)
        if len(target) < 3 or name.lower() in str(text).lower():
            continue
        best = None
        for size in (1, 2, 3):
            for i in range(len(words) - size + 1):
                phrase = " ".join(words[i:i + size])
                key = phonetic(phrase)
                if len(key) >= 3:
                    score = SequenceMatcher(None, key, target).ratio()
                    if score >= threshold and (best is None or score > best[0]):
                        best = (score, phrase)
        if best:
            found.append((best[1], name))
    return found


def normalized(text):
    return " ".join(re.sub(r"[^\w\s']", " ", str(text or "").lower()).split())


def is_noise(text):
    """Filler or a stray letter: nothing to answer ("D", "um", "by the way")."""
    words = normalized(text).replace("'", "")
    return not words or words in FILLER or (len(words) <= 2 and words not in {"no", "ok", "hi", "go"})


def offer_from(spoken):
    """'... Shall I open the first result and read it?' -> 'open the first result and read it'."""
    found = OFFER.findall(str(spoken or ""))
    if not found:
        return ""
    offer = found[-1].strip()
    offer = re.sub(r"\byour\b", "my", offer, flags=re.I)
    offer = re.sub(r"\byou\b", "me", offer, flags=re.I)
    return offer[:160]


def snapshot(brain):
    """Observed, read-only state of the PC right now. Each field says where it came from by its name."""
    from . import desktop
    started = time.monotonic()
    snap = {"now": datetime.now().strftime("%A %d %B %Y, %I:%M %p").replace(" 0", " ")}
    try:
        import win32gui
        import win32process
        import psutil
        ignored = set(getattr(desktop, "IGNORED_WINDOW_TITLES", ())) | {"Epsilon", "Program Manager",
                                                                        "Windows Input Experience"}
        hwnd = desktop._get_target_app_window()
        apps, seen = [], set()

        def label(handle):
            _, pid = win32process.GetWindowThreadProcessId(handle)
            process = psutil.Process(pid)
            exe = process.name().removesuffix(".exe")
            if exe.lower() == "opera":
                try:  # Opera GX shares opera.exe; its install folder tells them apart (and "GX" is often misheard)
                    return "Opera GX" if "opera gx" in process.exe().lower() else "Opera"
                except Exception:
                    return "Opera"
            return {"spotify": "Spotify", "code": "VS Code", "discord": "Discord",
                    "winword": "Word", "explorer": "File Explorer"}.get(exe.lower(), exe)

        if hwnd:
            snap["foreground"] = f"{label(hwnd)} - {win32gui.GetWindowText(hwnd)[:90]}"

        def collect(handle, _):
            if len(apps) >= 10 or not win32gui.IsWindowVisible(handle):
                return True
            title = win32gui.GetWindowText(handle)
            if not title or title in ignored:
                return True
            try:
                name = label(handle)
            except Exception:
                return True
            if name.lower() in ("textinputhost", "applicationframehost", "python", "pythonw") or name in seen:
                return True
            seen.add(name)
            apps.append(name + (" (minimized)" if win32gui.IsIconic(handle) else ""))
            return True
        win32gui.EnumWindows(collect, None)
        if apps:
            snap["open_apps"] = apps
    except Exception:
        pass
    try:
        media = desktop.now_playing()
        if media and media.get("title"):
            by = f" by {media['artist']}" if media.get("artist") else ""
            snap["playing"] = f"{media['title']}{by} ({media.get('app') or 'media'}, {media.get('status')})"
    except Exception:
        pass
    agent = getattr(brain, "agent", None)
    state = getattr(agent, "state", {}) if agent is not None else {}
    screen = state.get("last_screen") if isinstance(state, dict) else None
    if screen and time.time() - screen.get("at", 0) < 900:
        snap["last_screen_look"] = {"minutes_ago": round((time.time() - screen["at"]) / 60),
                                    "seen": screen.get("text", "")[:400]}
    results = state.get("last_results") if isinstance(state, dict) else None
    if results:
        snap["recent_actions"] = [{"action": r.get("tool"), "ok": r.get("ok"), "result": str(r.get("message", ""))[:120]}
                                  for r in results[-3:] if isinstance(r, dict)]
    for key in ("topic", "pending_question"):
        if isinstance(state, dict) and state.get(key):
            snap[key] = str(state[key])[:120]
    snap["_ms"] = round((time.monotonic() - started) * 1000)
    return snap


def messages(text, history, snap, epsilon_said="", offer=""):
    """Prompt for the understanding call; the worked examples form a stable prefix."""
    out = [{"role": "system", "content": PROMPT}]
    for request, answer in EXAMPLES:
        out.append({"role": "user", "content": json.dumps(request, ensure_ascii=False)})
        out.append({"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)})
    situation = {k: v for k, v in snap.items() if not k.startswith("_")}
    payload = {"situation": situation,
               "conversation": [f"{'Epsilon' if m['role'] == 'assistant' else 'User'}: {m['content'][:200]}"
                                for m in history[-7:-1]],
               "epsilon_said": epsilon_said[:300], "user": text}
    if offer:
        payload["pending_offer"] = offer
    apps = [re.sub(r"\s*\(minimized\)$", "", a) for a in situation.get("open_apps", [])]
    hints = sounds_like(text, apps)
    if hints:  # deterministic: speech recognition probably mangled an open app's name
        payload["probably_misheard"] = [f"'{heard}' sounds like the open app {app}" for heard, app in hints]
    out.append({"role": "user", "content": json.dumps(payload, ensure_ascii=False)})
    return out


def parse(raw, text):
    """Validated understanding, or None if the model output is unusable."""
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict) or value.get("route") not in ROUTES:
        return None
    request = str(value.get("request") or "").strip() or text
    return {"request": request, "act": value.get("act") if value.get("act") in ACTS else "request",
            "route": value["route"], "clear": bool(value.get("clear", True))}
