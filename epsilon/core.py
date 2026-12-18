"""Dependency-free configuration, cancellation and speech segmentation."""
from collections import deque
from dataclasses import asdict, dataclass, field as dataclass_field
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Settings:
    voice_backend: str = "classic"
    personaplex_voice: str = "NATF2.pt"
    personaplex_model_dir: str = "models/personaplex"
    personaplex_cpu_offload: bool = True
    personaplex_gpu_gb: float = 5.0
    personaplex_min_free_ram_gb: float = 16.0
    personaplex_startup_seconds: int = 300
    personaplex_prompt: str = ("You are Epsilon, a friendly female conversational companion. "
        "Speak naturally and concisely. Listen to interruptions and corrections. "
        "This voice session cannot control the computer or use tools. Never claim you opened, searched, "
        "saved, or changed anything. For computer actions ask the user to switch to classic assistant mode.")
    model: str = "qwen3:4b-instruct-2507-q4_K_M"
    whisper_model: str = "small"
    whisper_device: str = "cuda"
    tts_device: str = "cuda"
    tts_backend: str = "kokoro"  # kokoro, piper, or pocket
    piper_model: str = "models/piper/jarvis-high.onnx"
    piper_noise_scale: float = 0.6
    piper_noise_w: float = 0.8
    pocket_voice: str = "models/voices/jarvis.wav"
    pocket_temp: float = 0.3
    pocket_quantize: bool = False  # unquantized is ~1.8x faster on this CPU
    voice: str = "af_heart"
    voice_speed: float = 1.03
    input_device: object = None
    output_device: object = None
    idle_seconds: int = 180
    start_awake: bool = False
    wake_ack: str = "silent"
    passive_on_wake: bool = False
    standby_suggestions: bool = True
    wake_hotkey_key: str = "Space"
    wake_hotkey_fallback: str = "J"  # used when another app already owns Ctrl+Alt+<wake_hotkey_key>; "" = none
    silence_ms: int = 600
    speech_start_ms: int = 150
    max_utterance_seconds: int = 45
    vad_aggressiveness: int = 2
    min_rms: float = 0.004
    context_tokens: int = 3072
    reply_tokens: int = 220
    cpu_threads: int = 4
    audio_mode: str = "headphones"
    wake_phrases: tuple = ("epsilon", "hey epsilon", "wake up epsilon", "wake up", "hey jarvis")
    wake_model: str = "models/vosk-model-small-en-us-0.15"
    offline_models: bool = True
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_keep_alive: str = "30m"   # standby unloads explicitly; this only avoids cold reloads while awake
    # "balanced": after sleep the awake worker stays loaded (silent) for standby_grace_seconds so a quick re-wake
    # answers in under a second; a fullscreen app/game or a standby command frees it at once. "eco": free VRAM
    # the moment Epsilon sleeps (the behaviour before Phase 12).
    standby_policy: str = "balanced"
    standby_grace_seconds: int = 120
    tray_icon: bool = True           # notification-area icon: wake/standby, mute mic, logs, restart, quit (pystray)
    vision_model: str = "qwen3-vl:4b-instruct"
    vision_max_width: int = 1280
    clap_wake: bool = True           # double clap wakes from standby / reveals a hidden orb
    clap_min_peak: float = 0.08      # raise if random noises wake Epsilon, lower if claps are missed
    assistant_names: tuple = ("epsilon", "jarvis")
    group_followup_seconds: float = 6.0
    call_audio_device: object = None  # speaker whose output is heard in call mode; null = Windows default
    ack_actions: bool = True         # speak a cached acknowledgement immediately while slower actions run
    home_country: str = ""           # ISO code for holiday questions; empty = the Windows region (e.g. PH)
    # Phase 1: audio ducking and HUD chimes
    auto_duck: bool = True           # lower other apps while the user speaks and while Epsilon talks
    duck_level: float = 0.2          # fraction of each app's own volume kept while ducked
    hud_chimes: bool = True          # short synthesized cues (clap wake, hidden orb, finished task)
    # Phase 6: far-field speaker mode and recognition guardrails
    software_aec: bool = True        # speakers mode only: cancel Epsilon's own playback from the microphone
    barge_in_requires_wake_word: bool = True  # speakers mode only: interrupt playback only when addressed by name
    stt_preprocess: bool = True      # 80 Hz high-pass + level normalization + hallucination filter before Whisper
    # Phase 2: proactive briefings, watchdog and watchers
    morning_briefing: bool = True    # first wake of the day / return after a long absence
    briefing_auto_wake: bool = False # wake by itself to brief when the user returns after 2+ hours away
    weather_location: str = ""       # city for the briefing weather (Open-Meteo); empty = no weather
    watchdog_enabled: bool = True
    watchdog_gpu_temp_c: int = 85
    # Phase 3/4: background tasks, clipboard context and developer tools
    background_tasks: bool = True
    clipboard_context: bool = False  # opt-in: a recent clipboard preview is shown to the local model when asked about it
    dev_workspace: str = ""          # default project folder when VS Code's workspace can't be identified
    # Phase 5: smart end-of-turn detection and voice ID
    smart_turn_detection: bool = False
    voice_id_enabled: bool = False
    voice_id_threshold: float = 0.58
    # Phase 7: phone bridge and audio routing
    bridge_enabled: bool = False
    bridge_host: str = "127.0.0.1"   # 127.0.0.1 behind Tailscale Serve, or "tailscale" to bind the 100.x address
    bridge_port: int = 47864
    bridge_token: str = ""           # empty = generated once into secrets/bridge.json
    audio_sink: str = "follow_me"    # follow_me, pc, phone or both
    # Phase 10: standby quick commands and smarter passive listening
    standby_commands: bool = True    # "Epsilon, play some music" etc. run from standby without waking the GPU worker
    standby_whisper_model: str = "small"  # CPU Whisper pass for unclear/Tagalog standby commands; "" = Vosk text only
    standby_tagalog_model: str = "models/vosk-model-tl-ph-generic-0.6"  # optional Vosk Tagalog model (used if present)
    passive_offers: bool = True      # standby offers: reminders for "I shouldn't forget...", help with code errors
    passive_quiet_apps: bool = True  # no unprompted speech during calls, fullscreen games or presentations
    suggestion_cooldown_minutes: int = 120  # don't repeat a standby suggestion on the same topic within this window
    # Phase 12 PC routines: {"gaming mode": {"say": "...", "steps": [{"open": "steam"}, {"volume": 60}, ...]}}
    # (step kinds in epsilon/routines.py STEPS); "start gaming mode" runs one, awake or from standby.
    routines: dict = dataclass_field(default_factory=dict)
    # Phase 12 local notes Q&A: folders (PDF, DOCX, Markdown, text) indexed into memory.db for cited answers to
    # "what do my notes say about ..."; [] = off. "~" and %VARS% are expanded; never a whole drive.
    notes_folders: list = dataclass_field(default_factory=list)
    # Phase 13: Live Physical Camera Vision (PC webcam + phone rear camera)
    camera_enabled: bool = False
    camera_index: int = 0
    camera_fps: int = 30
    camera_yolo_enabled: bool = False
    camera_hand_tracking: bool = False
    # Phase 14: Minimalistic Animated Floating HUD Info Cards & Compact Corner Orb
    hud_cards_enabled: bool = True
    hud_card_duration_s: float = 8.0
    orb_size: int = 30                  # compact corner orb diameter in pixels (14..80)
    orb_corner: str = "top_right"       # top_right, bottom_right, top_left, bottom_left
    hud_card_position: str = "top_right"  # top_right | bottom_right | top_left | bottom_left (captions: bottom centre)
    # Skydive/Freefall-style local Computer Use (0 MB VRAM CPU UI-tree/frame-diff observer + click-through annotations)
    live_screen_observer: bool = True
    screen_observer_hz: float = 2.0
    screen_annotations_enabled: bool = True
    grounding_max_width: int = 960
    computer_use_mode: str = "auto"     # auto (BG UIA + Drive fallback), background, drive, dry_run
    gui_takeover_hook: bool = True      # WH_KEYBOARD_LL/WH_MOUSE_LL Esc-x2 stop & instant human takeover
    gui_streaming_vlm: bool = True      # stream 1-command-per-line VLM actions while executing live
    # Phase 15: Power-User Productivity & Media Suite
    focus_distraction_apps: tuple = ("discord", "steam", "twitch", "tiktok", "reddit")
    # Phase 16: USB / ESP32 Physical Hardware Bridge
    hardware_enabled: bool = False
    hardware_port: str = "auto"
    hardware_baud: int = 115200
    # Phase 17: Control Center, Study Intelligence, Notifications & Sentry
    vip_notifications: list = dataclass_field(default_factory=list)
    sentry_use_camera: bool = False
    # Phase 18: Autonomous Workflows, Utilities, Persona & Extensibility
    browser_cdp_enabled: bool = False
    browser_cdp_url: str = "http://127.0.0.1:9222"
    persona_mode: str = "auto"          # auto, normal, work, tutor
    late_night_hour: int = 23
    default_currency: str = "PHP"
    plugins_enabled: bool = True
    # Architecture Foundation Upgrades
    win_host_enabled: bool = False
    isolated_audio_worker: bool = False

    @classmethod
    def load(cls, path=None):
        path = Path(path or ROOT / "epsilon.json")
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown epsilon.json settings: {sorted(unknown)}")
        result = cls(**data)
        if result.voice_backend not in ("classic", "personaplex"):
            raise ValueError("voice_backend must be classic or personaplex")
        if result.tts_backend not in ("kokoro", "piper", "pocket"):
            raise ValueError("tts_backend must be kokoro, piper, or pocket")
        if result.personaplex_voice not in {f"{prefix}{i}.pt" for prefix, count in
                (("NATF", 4), ("VARF", 5), ("NATM", 4), ("VARM", 5)) for i in range(count)}:
            raise ValueError("Invalid PersonaPlex voice preset")
        if not 1 <= result.personaplex_gpu_gb <= 80 or not 4 <= result.personaplex_min_free_ram_gb <= 256:
            raise ValueError("Invalid PersonaPlex memory limits")
        if result.audio_mode not in ("auto", "headphones", "speakers"):
            raise ValueError("audio_mode must be auto, headphones, or speakers")
        if result.wake_ack not in ("silent", "brief"):
            raise ValueError("wake_ack must be silent or brief")
        if result.audio_sink not in ("follow_me", "pc", "phone", "both"):
            raise ValueError("audio_sink must be follow_me, pc, phone or both")
        if result.standby_policy not in ("balanced", "eco"):
            raise ValueError("standby_policy must be balanced or eco")
        if result.hud_card_position not in ("top_right", "bottom_right", "top_left", "bottom_left"):
            raise ValueError("hud_card_position must be top_right, bottom_right, top_left or bottom_left")
        if result.persona_mode not in ("auto", "normal", "work", "tutor"):
            raise ValueError("persona_mode must be auto, normal, work, or tutor")
        if result.orb_corner not in ("top_right", "bottom_right", "top_left", "bottom_left"):
            raise ValueError("orb_corner must be top_right, bottom_right, top_left, or bottom_left")
        if result.computer_use_mode not in ("auto", "background", "drive", "dry_run"):
            raise ValueError("computer_use_mode must be auto, background, drive, or dry_run")
        from .routines import validate as validate_routines
        result.routines = validate_routines(result.routines)
        from .notes import validate_folders
        result.notes_folders = validate_folders(result.notes_folders)
        for field, low, high in (("silence_ms", 300, 2000), ("speech_start_ms", 60, 600),
                                 ("standby_grace_seconds", 0, 900),
                                 ("idle_seconds", 0, 7200), ("max_utterance_seconds", 5, 120),
                                 ("vad_aggressiveness", 0, 3), ("cpu_threads", 1, 12),
                                 ("vision_max_width", 640, 3840), ("clap_min_peak", 0.01, 0.9),
                                 ("group_followup_seconds", 0, 30), ("duck_level", 0.0, 1.0),
                                 ("watchdog_gpu_temp_c", 50, 105), ("voice_id_threshold", 0.0, 1.0),
                                 ("bridge_port", 1024, 65535), ("suggestion_cooldown_minutes", 0, 1440),
                                 ("camera_index", 0, 16), ("camera_fps", 5, 60),
                                 ("hud_card_duration_s", 2.0, 60.0), ("orb_size", 14, 80),
                                 ("screen_observer_hz", 0.5, 5.0), ("grounding_max_width", 640, 1920),
                                 ("hardware_baud", 9600, 921600), ("late_night_hour", 0, 23)):
            if not low <= getattr(result, field) <= high:
                raise ValueError(f"{field} must be between {low} and {high}")
        return result

    def dict(self):
        return asdict(self)


class Cancelled(Exception):
    pass


def current(epoch):
    with epoch.get_lock():
        return epoch.value


def advance(epoch):
    with epoch.get_lock():
        epoch.value += 1
        return epoch.value


def check(epoch, turn):
    if current(epoch) != turn:
        raise Cancelled()


def begin_capture(capture, paused):
    with capture.get_lock():
        capture.value += 1
        paused.set()
        return capture.value


def finish_capture(capture, candidate, paused, epoch=None):
    """Noise resumes the old reply; recognized words commit a new response epoch."""
    with capture.get_lock():
        if capture.value != candidate:
            raise Cancelled()
        turn = advance(epoch) if epoch is not None else None
        paused.clear()
        return turn


def normalize(text):
    return re.sub(r"[^\w\s]", "", text.lower()).strip()


_HEADPHONE_RE = re.compile(
    r"\b(?:headphone|headset|earbud|earphone|airpods?|buds|in-ear|fantech|hyperx|steelseries|"
    r"arctis|razer|corsair|astro|sennheiser|beyerdynamic|cloud\s*(?:ii|iii|alpha|flight))\b", re.I)
_SPEAKER_RE = re.compile(
    r"\b(?:speaker|hdmi|displayport|monitor|tv|soundbar|line out|optical|spdif|nvidia high definition|"
    r"amd high definition|realtek digital|logitech|stereo)\b", re.I)


def classify_output_device(name):
    """Map a Windows playback device name to 'headphones' or 'speakers'."""
    label = str(name or "").strip()
    if not label:
        return "headphones"
    if _HEADPHONE_RE.search(label):
        return "headphones"
    if _SPEAKER_RE.search(label):
        return "speakers"
    return "speakers"


_CANCEL = r"stop talking|stop|cancel(?: that)?|never\s?mind(?: that)?|wait|hold up|forget it|forget about (?:it|the dark mode)|enough"
_SLEEP = r"go to sleep|sleep mode|sleep|(?:go )?stand\s?by|power down|goodbye|good night|go offline"


def _control_phrase(text, choices, lead=""):
    words = " ".join(re.findall(r"\w+", text.lower()))
    # Polite or cancelling lead-ins ("okay", "forget it, stand by") and trailing softeners ("for now").
    prefix = r"(?:(?:oh|yeah|um|uh|erm|hmm|well|so|that s fine|thats fine|that is fine|it s fine|its fine|could you|can you|you don t have to do that|just|ok|okay|hey|epsilon|jarvis|please|alright|all right|right|thanks|thank you|" + lead + r")\s+)*"
    suffix = r"(?:\s+(?:please|now|for now|for a bit|for a while|for a moment|then|thanks|thank you|sir))*"
    return bool(re.fullmatch(prefix + rf"({choices})(?:\s+\1)*" + suffix, words))


def is_sleep(text):
    # "Forget it. Stand by." and "What do you mean by that? Oh my god, okay, stand by." are standby requests.
    if _control_phrase(text, _SLEEP, lead=_CANCEL):
        return True
    raw = str(text or "").strip()
    if not raw:
        return False
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw) if s.strip()]
    tail = sentences[-1] if sentences else raw
    if "?" in tail:
        return False
    if _control_phrase(tail, _SLEEP, lead=_CANCEL):
        return True
    if re.search(r"\b(?:why|how|when|what|explain|don'?t|do not|never)\b", tail, re.I):
        return False
    parts = [p.strip() for p in re.split(r"[,;]+", tail) if p.strip()]
    return len(parts) >= 2 and _control_phrase(parts[-1], _SLEEP, lead=_CANCEL)


def is_stop(text):
    return _control_phrase(text, _CANCEL)


def _strip_name(text):
    return re.sub(r"^(?:hey|ok|okay|yo)?\s*(?:epsilon|jarvis)?\s*", "", normalize(text)).strip()


def is_hide(text):
    """Hide the orb but stay fully awake (unlike standby)."""
    return _strip_name(text) in {"hide", "hide yourself", "hide the ui", "hide the interface", "hide interface",
                                 "hide ui", "go invisible", "disappear", "go hide", "hide the orb", "hide please",
                                 "please hide", "get out of the way", "minimize yourself"}


def is_show(text):
    return _strip_name(text) in {"show yourself", "show", "unhide", "come back", "appear", "show the ui",
                                 "show the interface", "show ui", "show the orb", "where are you", "reappear",
                                 "wake up", "im here", "show up"}


class Segmenter:
    """30-ms PCM frames; onset is emitted before end-of-turn transcription.

    turn_detector (optional) has fast_ms, slow_ms and complete(pcm) -> True/False/None. At the first
    fast_ms pause it judges whether the utterance is finished: True ends the turn now, False waits up
    to slow_ms of silence, None (unavailable) falls back to the fixed silence_ms."""
    def __init__(self, config, turn_detector=None):
        self.config = config
        self.turn_detector = turn_detector
        self.last_silence_ms = 0
        self.last_verdict = None
        self.reset()

    def reset(self):
        # Keep the onset plus 360 ms of lead-in for weak initial consonants.
        self.pre = deque(maxlen=(self.config.speech_start_ms + 29) // 30 + 12)
        self.frames = []
        self.run = self.silent = 0
        self.active = False
        self.verdict = None
        self.checked = False

    def _ended(self):
        quiet = self.silent * 30
        detector = self.turn_detector
        if detector is None:
            return quiet >= self.config.silence_ms
        if quiet >= detector.fast_ms and not self.checked:
            self.checked = True
            try:
                self.verdict = detector.complete(b"".join(self.frames))
            except Exception:
                self.verdict = None
        if self.verdict is True:
            return True
        if self.verdict is False:
            return quiet >= detector.slow_ms
        return quiet >= self.config.silence_ms

    def feed(self, frame, speech):
        self.pre.append(frame)
        onset = False
        if not self.active:
            self.run = self.run + 1 if speech else 0
            if self.run * 30 >= self.config.speech_start_ms:
                self.active = True
                self.frames = list(self.pre)
                onset = True
        else:
            self.frames.append(frame)
            if speech:
                self.silent, self.checked, self.verdict = 0, False, None
            else:
                self.silent += 1
            if self._ended() or len(self.frames) * 30 >= self.config.max_utterance_seconds * 1000:
                self.last_silence_ms = self.silent * 30
                self.last_verdict = self.verdict
                audio = b"".join(self.frames)
                self.reset()
                return onset, audio
        return onset, None


def put_latest(q, value):
    """Bounded queues must never block the microphone callback."""
    import queue
    try:
        q.put_nowait(value)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(value)
        except queue.Full:
            pass
