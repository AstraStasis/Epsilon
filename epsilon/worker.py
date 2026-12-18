"""Disposable awake process: exiting it releases Torch, Whisper, OCR and CUDA."""
import json
import queue
import threading
import time
import traceback
from .core import Settings, Cancelled, advance, current, check, is_sleep, is_stop, put_latest, finish_capture


def always_heard(text):
    """Group mode never hides these, so the owner can't get stuck with a 'deaf' assistant."""
    from .core import is_hide, is_show, normalize
    from .group import parse_command
    said = normalize(text)
    return (is_sleep(text) or is_hide(text) or is_show(text) or parse_command(text) is not None
            or said in {"are you there", "you there", "can you hear me", "are you listening", "hello"})


class SpeechFragments:
    """Retain recognized clauses while another capture is in progress, never execute stale clauses."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.parts = []
        self.epoch = None
        self.started = 0

    def add(self, text, epoch, now=None):
        now = time.monotonic() if now is None else now
        if self.epoch != epoch or now - self.started > 45:
            self.clear()
            self.epoch, self.started = epoch, now
        if text and text.lower() not in {"[music]", "[silence]", "(music)"}:
            self.parts.append(text)
            self.parts = self.parts[-8:]

    def take(self, text, epoch):
        self.add(text, epoch)
        combined = " ".join(self.parts)
        self.clear()
        return combined


def can_announce(speech, playback_paused, jobs, commands, pending_confirmation, last_activity, now=None):
    """Proactive speech never talks over Epsilon, over the user, or into a conversation still in progress."""
    now = time.monotonic() if now is None else now
    return (not speech.busy() and not playback_paused.is_set() and jobs.empty() and commands.empty()
            and not pending_confirmation and now - last_activity > 2.0)


def park_cleanup(brain):
    """A warm (parked) worker keeps its models, never live sessions: standby releases the webcam and ends
    interpreter mode (Phase 13 privacy rule: the camera never runs while Epsilon is asleep)."""
    env = getattr(getattr(brain, "agent", None), "environment", None)
    session = getattr(env, "_live_camera", None)
    if session is not None and getattr(session, "active", False):
        try:
            env.close_live_camera()
        except Exception:
            import logging
            logging.getLogger("epsilon").exception("Couldn't close the live camera on standby")
    interp = getattr(brain, "_interpreter", None)
    if interp is not None and interp.active:
        interp.stop()
    observer = getattr(brain, "screen_observer", None)
    if observer is not None:
        try:
            observer.pause()
        except Exception:
            pass


def run_worker(config_data, commands, events, epoch, capture_id, playback_paused, phone_audio=None):
    startup_started = time.monotonic()
    config = Settings(**config_data)
    if config.voice_backend == "personaplex":
        from .personaplex import run_personaplex
        return run_personaplex(config, commands, events, epoch)
    import os
    if config.offline_models:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["OMP_NUM_THREADS"] = str(config.cpu_threads)
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    os.environ["SDL_DISABLE_IME"] = "1"
    def emit(kind, turn, value):
        put_latest(events, (kind, turn, value))
    speech = brain = screen_observer = None
    stopped = threading.Event()
    parked = threading.Event()  # warm standby (Phase 12): loaded but asleep; nothing is said until "unpark"
    jobs = queue.Queue(maxsize=3)
    processing = threading.Event()
    announcements = queue.Queue()           # (cue, text, offer): briefing, watchdog, watchers, finished tasks
    activity = {"at": time.monotonic(), "origin": "pc"}
    watchdog = None

    def announce(text, cue="alert", offer=""):
        if text:
            announcements.put((cue, str(text), offer or ""))
    try:
        def preload():
            try:
                import urllib.request
                data = json.dumps({"model": config.model, "prompt": "", "keep_alive": config.ollama_keep_alive,
                                   "options": {"num_ctx": config.context_tokens}}).encode()
                request = urllib.request.Request(config.ollama_url.rstrip("/") + "/api/generate", data=data,
                                                   headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=60) as response:
                    response.read()
                emit("metric", current(epoch), {"brain_ready_ms": round((time.monotonic() - startup_started) * 1000)})
            except Exception as exc:
                emit("error", current(epoch), f"Language model preload: {exc}")
        warmer = threading.Thread(target=preload, daemon=True)
        warmer.start()
        from .speech import Speech, Recognizer
        # Load Whisper (CUDA) in parallel while TTS (CPU/CUDA) initializes.
        rec_box = {}
        def load_recognizer():
            try:
                rec_box["value"] = Recognizer(config)
                emit("metric", current(epoch), {"stt_ready_ms": round((time.monotonic() - startup_started) * 1000)})
            except Exception as exc:
                rec_box["error"] = exc
        rec_thread = threading.Thread(target=load_recognizer, daemon=True)
        rec_thread.start()
        speech = Speech(config, epoch, emit, playback_paused, phone_out=phone_audio)
        from .brain import Brain, desktop
        desktop._SLEEP_FLAG = False
        desktop.set_state = lambda state: None
        desktop.hide_ui_overlay = lambda: emit("hidden", current(epoch), True)
        desktop.show_ui_overlay = lambda: emit("hidden", current(epoch), False)
        desktop.enter_sleep_mode = lambda: (emit("sleep", current(epoch), True) or "Entering standby, sir.")
        desktop.AVAILABLE_TOOLS["enter_sleep_mode"] = desktop.enter_sleep_mode
        brain = Brain(config, speech, epoch, emit)
        brain.announce = announce
        if getattr(config, "live_screen_observer", True):
            try:
                from .screen_observer import ScreenObserver
                from .runtime import fullscreen_busy
                screen_observer = ScreenObserver(
                    hz=getattr(config, "screen_observer_hz", 2.0),
                    suppress_check=fullscreen_busy,
                ).start()
                brain.screen_observer = screen_observer
            except Exception as exc:
                emit("error", current(epoch), f"Screen observer: {exc}")
                screen_observer = None
        rec_thread.join()
        if "error" in rec_box:
            raise rec_box["error"]
        recognizer = rec_box["value"]
        voice = None
        speaker_tracker = None
        if config.voice_id_enabled:
            from .speaker_id import SpeakerTracker, load as load_voice
            voice = load_voice(config)
            if voice is not None and voice.owner is None:
                voice = None  # nobody enrolled: everyone is treated as the owner, as before
            elif voice is not None:
                speaker_tracker = SpeakerTracker(threshold=voice.threshold)
        from datetime import datetime
        from . import proactive
        briefing_state = proactive.ProactiveState()
        last_brief = [-1e9]

        def start_briefing(reason):
            if time.monotonic() - last_brief[0] < 600:
                return  # the morning briefing already covered a "welcome back" on the same wake
            last_brief[0] = time.monotonic()
            if proactive.should_brief(briefing_state.load(), datetime.now()) == "morning":
                reason = "morning"  # first briefing of the day greets properly even after an absence
            briefing_state.update(last_briefing=datetime.now().date().isoformat())
            def run():
                try:
                    announce(proactive.gather_briefing(config, brain.reminders, reason, briefing_state), "briefing")
                except Exception as exc:
                    emit("error", current(epoch), f"Briefing: {exc}")
            threading.Thread(target=run, daemon=True, name="epsilon-briefing").start()

        if config.morning_briefing and proactive.should_brief(briefing_state.load(), datetime.now()) == "morning":
            start_briefing("morning")
        if config.watchdog_enabled:
            watchdog = proactive.Watchdog(config, announce).start()
        if config.background_tasks:
            from .tasks import TaskManager
            brain.tasks = TaskManager(brain, announce, foreground_busy=lambda: processing.is_set() or speech.busy())

        def deliver(cue, text, offer=""):
            """Speak one announcement as its own turn; the user's speech cancels it like any reply."""
            from .routines import quiet_active
            if cue == "briefing" and quiet_active():
                emit("metric", current(epoch), {"announcement_skipped": "briefing (quiet mode)"})
                return  # unprompted; "brief me" still works. Watchers, tasks and timers were asked for: they speak.
            brain.commit_heard()
            turn = advance(epoch)  # its own turn, so the transcript records it once
            brain.turn = brain.last_turn = turn
            speech.bind(turn)
            speech.set_origin(turn, activity["origin"])
            try:
                if cue != "briefing":
                    speech.enqueue_chime(cue, turn)
                if cue == "alert":
                    text = "Pardon the interruption, sir. " + text
                brain._speak_text(text)
                while speech.busy(turn) and current(epoch) == turn and not stopped.wait(0.05):
                    pass
            except Cancelled:
                pass
            if offer:
                # "Shall I open it?" -> "yes" opens the exact file, not whatever "it" resolves to later.
                brain.commit_heard()
                brain._offer = (offer, time.time())
            emit("metric", turn, {"announcement": cue})
            activity["at"] = time.monotonic()

        def work():
            # COM is per-thread; desktop UI Automation must run in an initialized apartment.
            try:
                import pythoncom
                import sys
                pythoncom.CoInitializeEx(getattr(sys, "coinit_flags", pythoncom.COINIT_APARTMENTTHREADED))
            except ImportError:
                pythoncom = None
            try:
                last_reminder_check = 0
                while not stopped.is_set():
                    try:
                        turn, text, source = jobs.get(timeout=0.1)
                    except queue.Empty:
                        # every second: a timer should go off on time (reminders.json is a few hundred bytes)
                        if time.monotonic() - last_reminder_check > 1 and not speech.busy() and not parked.is_set():
                            last_reminder_check = time.monotonic()
                            try:
                                for item in brain.reminders.due()[:1]:
                                    from .timers import announcement
                                    turn = current(epoch)
                                    brain.commit_heard()
                                    brain.turn = turn
                                    speech.bind(turn)
                                    alert = announcement(item)
                                    if item.get("kind") in ("timer", "alarm"):
                                        speech.enqueue_chime("alert", turn)
                                    speech.enqueue_sentence(alert)
                                    while speech.busy(turn) and current(epoch) == turn and not stopped.wait(0.05):
                                        pass
                                    if current(epoch) == turn and alert in speech.heard(turn):
                                        brain.reminders.delivered(item)
                            except Exception as exc:
                                emit("error", current(epoch), f"Reminder: {exc}")
                        if not announcements.empty() and not parked.is_set() and can_announce(
                                speech, playback_paused, jobs, commands, brain.pending_confirmation, activity["at"]):
                            try:
                                deliver(*announcements.get_nowait())
                            except queue.Empty:
                                pass
                            except Exception as exc:
                                emit("error", current(epoch), f"Announcement: {exc}")
                        continue
                    if turn != current(epoch):
                        continue
                    activity["at"] = time.monotonic()
                    processing.set()
                    try:
                        if source == "ambient":
                            brain.turn = turn
                            speech.bind(turn)
                            candidate, context = text
                            suggestion = brain.ambient_suggestion(context)
                            check(epoch, turn)
                            from .routines import quiet_active
                            if (brain.room.passive and current(capture_id) == candidate and suggestion
                                    and not playback_paused.is_set() and not quiet_active()):
                                speech.enqueue_sentence(suggestion)
                        else:
                            brain.process(text, turn, source)
                    except Cancelled:
                        pass
                    except Exception as exc:
                        emit("error", turn, f"Voice worker: {exc}")
                    finally:
                        processing.clear()
                        activity["at"] = time.monotonic()
            finally:
                if pythoncom:
                    pythoncom.CoUninitialize()

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        # Ollama preload finishes in the background so speech & listening are ready immediately.
        emit("ready", current(epoch), True)
        if config.wake_ack == "brief" and not playback_paused.is_set() and commands.empty():
            speech.enqueue_sentence("Yes, sir?", current(epoch))
        from .brain import WARM_PHRASES
        speech.warm(WARM_PHRASES)
        if config.standby_commands or config.passive_offers:
            # The standby supervisor plays these from the cache in this voice (it never loads a TTS model).
            from .standby_commands import PHRASES
            speech.warm(PHRASES.values())
        room = brain.room
        last_status = 0
        was_speaking = False
        held = False
        import re
        incomplete = None
        fragments = SpeechFragments()
        next_suggestion = 0
        while not stopped.is_set():
            if incomplete and time.monotonic() >= incomplete[0] and not playback_paused.is_set():
                _, old_turn, fragment, fragment_source = incomplete
                incomplete = None
                if old_turn == current(epoch):
                    put_latest(jobs, (old_turn, fragment, fragment_source))
            if time.monotonic() - last_status > 0.2:
                talking = speech.busy()
                emit("busy", current(epoch), processing.is_set() or talking)
                if was_speaking and not talking:
                    room.last_reply_at = time.monotonic()  # opens the group-mode follow-up window
                was_speaking = talking
                last_status = time.monotonic()
                hold = not announcements.empty() or bool(getattr(brain, "tasks", None) and brain.tasks.active())
                if hold != held:
                    held = hold
                    emit("hold", 0, hold)
            try:
                kind, turn, payload = commands.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "shutdown":
                break
            if kind == "park":  # the supervisor went to standby but keeps this worker warm for a quick re-wake
                parked.set()
                incomplete = None
                fragments.clear()
                brain.pending_confirmation = None  # "say confirm" never survives a sleep (as with a new worker)
                brain._offer = None
                park_cleanup(brain)
                continue
            if kind == "unpark":
                parked.clear()
                if screen_observer is not None:
                    screen_observer.resume()
                activity["at"] = time.monotonic()
                held = None  # report background work again: the supervisor reset its idea of it on sleep
                emit("ready", current(epoch), True)
                if (config.wake_ack == "brief" and (payload or {}).get("greet", True)
                        and not playback_paused.is_set() and commands.empty()):
                    speech.enqueue_sentence("Yes, sir?", current(epoch))
                if config.morning_briefing and proactive.should_brief(briefing_state.load(), datetime.now()) == "morning":
                    start_briefing("morning")
                continue
            if kind == "call_audio":
                # Remote voices from the loopback device: always transcribed for context, answered only by name.
                try:
                    heard = desktop._normalize_stt_text(recognizer.transcribe(payload)).strip()
                except Exception as exc:
                    emit("error", current(epoch), f"Call recognition: {exc}")
                    continue
                if not heard or heard.lower() in {"[music]", "[silence]", "(music)"}:
                    continue
                room.add("call", heard)
                emit("transcript", current(epoch), f"[call] {heard}")
                if room.mentions_name(heard) and not is_sleep(heard):
                    request = room.strip_name(heard)
                    if request:
                        put_latest(jobs, (advance(epoch), request, "call"))
                continue
            if kind == "group":
                room.enabled = bool(payload)
                continue
            if kind == "announce":  # a watcher fired (supervisor) - spoken when the user is idle
                announce(payload.get("text", ""), payload.get("cue", "alert"))
                continue
            if kind == "briefing":  # the user came back after a long absence
                if config.morning_briefing:
                    start_briefing(payload.get("reason", "return"))
                continue
            if kind == "phone":  # the phone bridge connected/disconnected
                speech.phone_ready = bool(payload.get("connected"))
                continue
            if kind == "sink":  # follow_me | pc | phone | both (phone quick setting or supervisor state)
                speech.sink_mode = payload
                continue
            if kind == "audio_mode":  # auto audio_mode changed between headphones and speakers
                config.audio_mode = payload
                continue
            origin, text_source = "pc", "mic"
            if kind == "text" and isinstance(payload, dict):
                # standby offers ("Want me to look at that error?" -> "yes") come from an unverified voice
                text_source = "mic_unverified" if payload.get("source") == "mic_unverified" else "mic"
                origin, payload = payload.get("origin", "pc"), payload.get("text", "")
            if kind != "audio" and turn != current(epoch):
                continue
            if kind == "text":
                fragments.clear()
            if kind == "say":
                speech.enqueue_sentence(payload, turn)
                continue
            voice_source = text_source
            if kind == "audio":
                candidate = turn
                meta = payload if isinstance(payload, dict) else {}
                origin = meta.get("origin", "pc")
                recognition_epoch = payload.get("epoch") if isinstance(payload, dict) else current(epoch)
                payload = payload["pcm"] if isinstance(payload, dict) else payload
                if recognition_epoch != current(epoch):
                    continue  # A typed request/standby already superseded this queued audio.
                started = time.monotonic()
                duration_ms = len(payload) // 32
                if not meta.get("echo_risk"):
                    emit("state", current(epoch), "thinking")
                who, id_thread, speaker = {}, None, "unknown"
                if voice is not None and meta.get("origin", "pc") == "pc":
                    # Voice ID runs beside Whisper (CPU vs GPU), so it adds no latency.
                    id_thread = threading.Thread(target=lambda pcm=payload, box=who: box.update(result=voice.identify(pcm)),
                                                 daemon=True)
                    id_thread.start()
                try:
                    payload = recognizer.transcribe(payload)
                    check(epoch, recognition_epoch)
                    if id_thread is not None:
                        id_thread.join(timeout=1.0)
                        speaker, score = who.get("result", ("unknown", None))
                        voiced = (getattr(recognizer, "last", None) or {}).get("voiced_ratio")
                        voice_source = (speaker_tracker.resolve(speaker, score=score, seconds=duration_ms / 1000,
                                                                voiced_ratio=voiced)
                                        if speaker_tracker is not None
                                        else {"guest": "guest", "unknown": "mic_unverified"}.get(speaker, "mic"))
                        emit("metric", current(epoch), {"speaker": speaker, "voice_score": score,
                                                        **({"inherited": True} if voice_source == "mic_inherited" else {}),
                                                        **({"weak_guest": True} if speaker == "guest"
                                                           and voice_source != "guest" else {})})
                except Cancelled:
                    continue
                except Exception as exc:
                    try:
                        finish_capture(capture_id, candidate, playback_paused)
                    except Cancelled:
                        pass
                    emit("error", current(epoch), f"Recognition: {exc}")
                    continue
                emit("metric", current(epoch), {"transcription_ms": round((time.monotonic()-started)*1000),
                                                "audio_ms": duration_ms, "candidate": candidate, "recognized": bool(payload),
                                                **getattr(recognizer, "last", {})})
                if candidate != current(capture_id):
                    fragments.add(desktop._normalize_stt_text(str(payload)).strip(), recognition_epoch)
                    emit("metric", current(epoch), {"retained_speech_fragment": candidate})
                    continue
            if kind not in ("audio", "text"):
                continue
            text = desktop._normalize_stt_text(str(payload)).strip()
            if kind == "audio" and text and (meta.get("echo_risk") or meta.get("during_playback")):
                # Captured while Epsilon was talking: is it the user, or Epsilon heard through the mic (PC or phone)?
                from .audio_dsp import echo_overlap, self_echo_verdict
                recent = speech.recent_text()
                eff_mode = meta.get("audio_mode") or config.audio_mode
                require_name = bool(config.barge_in_requires_wake_word and eff_mode == "speakers" and not meta.get("ptt"))
                verdict = self_echo_verdict(
                    text, recent, echo_risk=bool(meta.get("echo_risk")),
                    require_name=require_name,
                    names=config.assistant_names, control=is_stop(text) or is_sleep(text),
                    verified_owner=(speaker == "owner" and voice_source == "mic"),
                    duration_ms=duration_ms)
                overlap = round(echo_overlap(text, recent), 2) if recent else 0.0
                named = any(n.lower() in text.lower() for n in config.assistant_names)
                emit("metric", current(epoch), {
                    "interruption_check": candidate, "origin": origin,
                    "during_playback": bool(meta.get("during_playback")),
                    "echo_risk": bool(meta.get("echo_risk")), "echo_overlap": overlap,
                    "named": named, "verdict": verdict})
                if verdict != "accept":
                    if not meta.get("echo_risk"):
                        try:  # reply was paused at onset; resume it
                            finish_capture(capture_id, candidate, playback_paused)
                        except Cancelled:
                            pass
                    emit("metric", current(epoch), {"self_echo_dropped": candidate, "reason": verdict, "origin": origin})
                    continue
            if kind == "audio":
                if is_stop(text) or is_sleep(text):
                    fragments.clear()
                else:
                    text = fragments.take(text, current(epoch))
            # Short conversational replies ("yes", "thanks", "goodbye") are legitimate.
            # Acoustic confidence filtering belongs in recognition, not a word blacklist.
            if not text or text.lower() in {"[music]", "[silence]", "(music)"}:
                if kind == "audio":
                    try:
                        finish_capture(capture_id, candidate, playback_paused)
                    except Cancelled:
                        pass
                    emit("metric", current(epoch), {"rejected_audio": candidate, "reply_preserved": True})
                continue
            from .group import parse_command
            passive_input = room.passive and room.strip_name(text) == text.strip()
            control = (is_sleep(text) or is_stop(text) or parse_command(text) is not None) if room.passive else always_heard(text)
            if kind == "audio" and origin == "pc" and (passive_input or room.enabled and not room.addressed(text, "mic")) and not (
                    is_stop(text) and speech.busy()) and not control:
                # Group mode: people talking to each other. Keep it as context and resume any reply.
                if room.passive:
                    room.ambient_lines.append(text)
                else:
                    room.add("mic", text)
                    emit("transcript", current(epoch), f"[room] {text}")
                try:
                    finish_capture(capture_id, candidate, playback_paused)
                except Cancelled:
                    continue
                if (passive_input and len(text.split()) >= 5 and not processing.is_set() and not speech.busy()
                        and jobs.empty() and not brain.pending_confirmation and time.monotonic() >= next_suggestion):
                    next_suggestion = time.monotonic() + 60
                    put_latest(jobs, (advance(epoch), (candidate, "\n".join(list(room.ambient_lines)[-5:])), "ambient"))
                emit("state", current(epoch), "speaking" if speech.busy() else "idle")
                continue
            if kind == "audio":
                try:
                    turn = finish_capture(capture_id, candidate, playback_paused, epoch)
                except Cancelled:
                    fragments.add(text, recognition_epoch)
                    continue
            if room.enabled:
                room.add("mic", text)
            speech.set_origin(turn, origin)  # follow_me: the reply plays on the device that asked
            activity["origin"] = origin
            emit("transcript", turn, text)
            if is_sleep(text):
                incomplete = None
                emit("sleep", turn, True)
            elif is_stop(text):
                incomplete = None
                brain.pending_confirmation = None
                brain.clear_annotations()
                emit("state", turn, "idle")
            else:
                text = re.sub(r"^(?:(?:hey|ok|okay|yo)\s+)?(?:epsilon|jarvis)[\s,.:!?-]*", "", text, flags=re.I).strip()
                if text:
                    if incomplete and kind == "audio" and turn == incomplete[1] + 1:
                        text = incomplete[2].rstrip(" .") + " " + text
                    incomplete = None
                    if kind == "audio" and (re.fullmatch(r"(?:okay|ok|well|so|and|but|um|uh)(?:[ ,]+(?:okay|ok|well|so|and|but|um|uh))*[ .!?]*", text, re.I)
                            or re.search(r"\b(?:i (?:want|wanted|need) to(?: add)?|and then|in order to)[ .]*$", text, re.I)):
                        incomplete = (time.monotonic() + 2.2, turn, text, voice_source)
                    else:
                        put_latest(jobs, (turn, text, voice_source))
                else:
                    speech.enqueue_sentence("Yes, sir?", turn)
        stopped.set()
        if watchdog is not None:
            watchdog.stop()
        if getattr(brain, "tasks", None) is not None:
            brain.tasks.shutdown()
        thread.join(timeout=1)
        if not thread.is_alive():
            brain.commit_heard()
    except Exception as exc:
        emit("fatal", current(epoch), f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        stopped.set()
        if screen_observer is not None:
            screen_observer.stop()
        if speech is not None:
            speech.close()

