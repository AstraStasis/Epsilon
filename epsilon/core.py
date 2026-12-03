"""Dependency-free configuration, cancellation and speech segmentation."""
from collections import deque
from dataclasses import asdict, dataclass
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
    vision_model: str = "qwen3-vl:4b-instruct"
    vision_max_width: int = 1280
    clap_wake: bool = True           # double clap wakes from standby / reveals a hidden orb
    clap_min_peak: float = 0.08      # raise if random noises wake Epsilon, lower if claps are missed
    assistant_names: tuple = ("epsilon", "jarvis")
    group_followup_seconds: float = 6.0
    call_audio_device: object = None  # speaker whose output is heard in call mode; null = Windows default
    ack_actions: bool = False        # optional legacy spoken acknowledgement after an actual plan
    home_country: str = ""           # ISO code for holiday questions; empty = the Windows region (e.g. PH)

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
        if result.audio_mode not in ("headphones", "speakers"):
            raise ValueError("audio_mode must be headphones or speakers")
        if result.wake_ack not in ("silent", "brief"):
            raise ValueError("wake_ack must be silent or brief")
        for field, low, high in (("silence_ms", 300, 2000), ("speech_start_ms", 60, 600),
                                 ("idle_seconds", 0, 7200), ("max_utterance_seconds", 5, 120),
                                 ("vad_aggressiveness", 0, 3), ("cpu_threads", 1, 12),
                                 ("vision_max_width", 640, 3840), ("clap_min_peak", 0.01, 0.9),
                                 ("group_followup_seconds", 0, 30)):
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


_CANCEL = r"stop talking|stop|cancel(?: that)?|never\s?mind(?: that)?|wait|hold up|forget it|forget about (?:it|the dark mode)|enough"
_SLEEP = r"go to sleep|sleep mode|sleep|(?:go )?stand\s?by|power down|goodbye|good night|go offline"


def _control_phrase(text, choices, lead=""):
    words = " ".join(re.findall(r"\w+", text.lower()))
    # Polite or cancelling lead-ins ("okay", "forget it, stand by") and trailing softeners ("for now").
    prefix = r"(?:(?:oh|yeah|um|uh|erm|hmm|well|so|could you|can you|you don t have to do that|just|ok|okay|hey|epsilon|jarvis|please|alright|all right|right|thanks|thank you|" + lead + r")\s+)*"
    suffix = r"(?:\s+(?:please|now|for now|for a bit|for a while|for a moment|then|thanks|thank you|sir))*"
    return bool(re.fullmatch(prefix + rf"({choices})(?:\s+\1)*" + suffix, words))


def is_sleep(text):
    # "Forget it. Stand by." is one standby request, not a cancel followed by a new task.
    return _control_phrase(text, _SLEEP, lead=_CANCEL)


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
    """30-ms PCM frames; onset is emitted before end-of-turn transcription."""
    def __init__(self, config):
        self.config = config
        self.reset()

    def reset(self):
        # Keep the onset plus 360 ms of lead-in for weak initial consonants.
        self.pre = deque(maxlen=(self.config.speech_start_ms + 29) // 30 + 12)
        self.frames = []
        self.run = self.silent = 0
        self.active = False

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
            self.silent = 0 if speech else self.silent + 1
            if (self.silent * 30 >= self.config.silence_ms or
                    len(self.frames) * 30 >= self.config.max_utterance_seconds * 1000):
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
