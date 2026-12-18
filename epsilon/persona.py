"""Phase 18: Adaptive Persona Modes & Late-Night Tone Adaptation.

Pure helper module (zero heavy imports) providing concise system-prompt guidance for:
  - `normal`: default dry, calm, concise Jarvis tone
  - `work`: ultra-terse, bullet/fact-first, zero small talk
  - `tutor`: patient, step-by-step explanations that verify understanding
  - `auto`: switches subtly to calmer, quieter late-night tone after `late_night_hour` (default 23:00)
"""
from datetime import datetime

PERSONA_MODES = ("normal", "work", "tutor", "auto")

PERSONA_PROMPTS = {
    "normal": "",
    "work": (
        "Persona: Work mode. Be ultra-terse, direct, and technical. Skip pleasantries and filler; "
        "lead with the answer, command, or concrete next step in 1-2 short sentences."
    ),
    "tutor": (
        "Persona: Study/Tutor mode. Explain concepts clearly step by step with intuition first, "
        "avoid skipping reasoning steps, and invite a quick follow-up question when helpful."
    ),
    "late_night": (
        "Persona: Late-night calm mode. Keep replies soft-spoken, unhurried, and brief."
    ),
}


def normalize_persona(mode):
    m = str(mode or "auto").strip().lower()
    if m in ("study", "teacher", "learning"):
        return "tutor"
    if m in ("focus", "brief", "concise", "developer", "dev"):
        return "work"
    if m in ("default", "standard", "jarvis"):
        return "normal"
    return m if m in PERSONA_MODES else "auto"


def is_late_night(now=None, late_night_hour=23, morning_hour=6):
    dt = now or datetime.now()
    hour = int(dt.hour)
    start = max(0, min(23, int(late_night_hour)))
    end = max(0, min(23, int(morning_hour)))
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


def effective_persona(mode="auto", *, now=None, late_night_hour=23):
    """Resolves the active persona key (`normal`, `work`, `tutor`, or `late_night`)."""
    norm = normalize_persona(mode)
    if norm in ("work", "tutor", "normal"):
        return norm
    return "late_night" if is_late_night(now=now, late_night_hour=late_night_hour) else "normal"


def persona_instruction(mode="auto", *, now=None, late_night_hour=23):
    """Returns the extra system prompt line for the active persona (or '' for default)."""
    return PERSONA_PROMPTS.get(effective_persona(mode, now=now, late_night_hour=late_night_hour), "")
