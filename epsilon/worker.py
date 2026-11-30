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


def run_worker(config_data, commands, events, epoch, capture_id, playback_paused):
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
    speech = brain = None
    stopped = threading.Event()
    jobs = queue.Queue(maxsize=3)
    processing = threading.Event()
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
            except Exception as exc:
                rec_box["error"] = exc
        rec_thread = threading.Thread(target=load_recognizer, daemon=True)
        rec_thread.start()
        speech = Speech(config, epoch, emit, playback_paused)
        from .brain import Brain, desktop
        desktop._SLEEP_FLAG = False
        desktop.set_state = lambda state: None
        desktop.hide_ui_overlay = lambda: emit("hidden", current(epoch), True)
        desktop.show_ui_overlay = lambda: emit("hidden", current(epoch), False)
        desktop.enter_sleep_mode = lambda: (emit("sleep", current(epoch), True) or "Entering standby, sir.")
        desktop.AVAILABLE_TOOLS["enter_sleep_mode"] = desktop.enter_sleep_mode
        brain = Brain(config, speech, epoch, emit)
        rec_thread.join()
        if "error" in rec_box:
            raise rec_box["error"]
        recognizer = rec_box["value"]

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
                        if time.monotonic() - last_reminder_check > 4 and not speech.busy():
                            last_reminder_check = time.monotonic()
                            try:
                                for item in brain.reminders.due()[:1]:
                                    turn = current(epoch)
                                    brain.commit_heard()
                                    brain.turn = turn
                                    speech.bind(turn)
                                    alert = "Pardon the interruption, sir. A reminder: " + item["text"]
                                    speech.enqueue_sentence(alert)
                                    while speech.busy(turn) and current(epoch) == turn and not stopped.wait(0.05):
                                        pass
                                    if current(epoch) == turn and alert in speech.heard(turn):
                                        brain.reminders.delivered(item)
                            except Exception as exc:
                                emit("error", current(epoch), f"Reminder: {exc}")
                        continue
                    if turn != current(epoch):
                        continue
                    processing.set()
                    try:
                        if source == "ambient":
                            brain.turn = turn
                            speech.bind(turn)
                            candidate, context = text
                            suggestion = brain.ambient_suggestion(context)
                            check(epoch, turn)
                            if (brain.room.passive and current(capture_id) == candidate and suggestion
                                    and not playback_paused.is_set()):
                                speech.enqueue_sentence(suggestion)
                        else:
                            brain.process(text, turn, source)
                    except Cancelled:
                        pass
                    except Exception as exc:
                        emit("error", turn, f"Voice worker: {exc}")
                    finally:
                        processing.clear()
            finally:
                if pythoncom:
                    pythoncom.CoUninitialize()

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        # Ollama preload finishes in the background so speech & listening are ready immediately.
        emit("ready", current(epoch), True)
        speech.enqueue_sentence("Systems online, sir. At your service.", current(epoch))
        from .brain import WARM_PHRASES
        speech.warm(WARM_PHRASES)
        room = brain.room
        last_status = 0
        was_speaking = False
        import re
        incomplete = None
        next_suggestion = 0
        while not stopped.is_set():
            if incomplete and time.monotonic() >= incomplete[0] and not playback_paused.is_set():
                _, old_turn, fragment = incomplete
                incomplete = None
                if old_turn == current(epoch):
                    put_latest(jobs, (old_turn, fragment, "mic"))
            if time.monotonic() - last_status > 0.2:
                talking = speech.busy()
                emit("busy", current(epoch), processing.is_set() or talking)
                if was_speaking and not talking:
                    room.last_reply_at = time.monotonic()  # opens the group-mode follow-up window
                was_speaking = talking
                last_status = time.monotonic()
            try:
                kind, turn, payload = commands.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "shutdown":
                break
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
            if kind == "audio" and turn != current(capture_id):
                continue
            if kind != "audio" and turn != current(epoch):
                continue
            if kind == "say":
                speech.enqueue_sentence(payload, turn)
                continue
            if kind == "audio":
                candidate = turn
                started = time.monotonic()
                duration_ms = len(payload) // 32
                emit("state", current(epoch), "thinking")
                try:
                    payload = recognizer.transcribe(payload)
                    check(capture_id, candidate)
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
                                                "audio_ms": duration_ms, "candidate": candidate, "recognized": bool(payload)})
            if kind not in ("audio", "text"):
                continue
            text = desktop._normalize_stt_text(str(payload)).strip()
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
            if kind == "audio" and (passive_input or room.enabled and not room.addressed(text, "mic")) and not (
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
                    continue
            if room.enabled:
                room.add("mic", text)
            emit("transcript", turn, text)
            if is_sleep(text):
                incomplete = None
                emit("sleep", turn, True)
            elif is_stop(text):
                incomplete = None
                brain.pending_confirmation = None
                emit("state", turn, "idle")
            else:
                text = re.sub(r"^(?:(?:hey|ok|okay|yo)\s+)?(?:epsilon|jarvis)[\s,.:!?-]*", "", text, flags=re.I).strip()
                if text:
                    if incomplete and kind == "audio" and turn == incomplete[1] + 1:
                        text = incomplete[2].rstrip(" .") + " " + text
                    incomplete = None
                    if kind == "audio" and re.search(r"\b(?:i (?:want|wanted|need) to(?: add)?|and then|in order to)[ .]*$", text, re.I):
                        incomplete = (time.monotonic() + 2.2, turn, text)
                    else:
                        put_latest(jobs, (turn, text, "mic"))
                else:
                    speech.enqueue_sentence("Yes, sir?", turn)
        stopped.set()
        thread.join(timeout=1)
        if not thread.is_alive():
            brain.commit_heard()
    except Exception as exc:
        emit("fatal", current(epoch), f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        stopped.set()
        if speech is not None:
            speech.close()

