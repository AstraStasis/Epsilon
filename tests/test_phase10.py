"""Phase 10: "Epsilon, ..." commands from standby (EN + Tagalog/Taglish) and smarter passive listening.

Nothing here loads Vosk, Whisper, Ollama or a TTS model: recognizers, the intent model and Windows actions are fakes."""
import io
import json
import queue
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from epsilon import speech, standby, standby_commands as sc
from epsilon.core import ROOT, Settings
from epsilon.runtime import Supervisor


class ListQueue(list):
    def put(self, item):
        self.append(item)


class FakeRecognizer:
    """Vosk stand-in: returns one final result per 'utterance' after `every` frames."""
    def __init__(self, results, every=1):
        self.results, self.every, self.fed = list(results), every, 0

    def Reset(self):
        pass

    def AcceptWaveform(self, frame):
        self.fed += 1
        return self.fed % self.every == 0 and bool(self.results)

    def Result(self):
        return json.dumps(self.results.pop(0))

    def FinalResult(self):
        return json.dumps(self.results.pop(0) if self.results else {"text": ""})


def vosk_result(text, conf=0.95):
    return {"text": text, "result": [{"word": w, "conf": conf} for w in text.split()]}


def supervisor(**settings):
    runtime = Supervisor(Settings(passive_quiet_apps=False, hud_chimes=False, **settings))
    runtime.ctx = Mock()
    runtime._wake_model = object()
    return runtime


class SettingsTests(unittest.TestCase):
    def test_new_fields_and_example_config_load(self):
        config = Settings.load(ROOT / "epsilon.example.json")
        self.assertTrue(config.standby_commands)
        self.assertTrue(config.passive_offers)
        self.assertEqual(config.suggestion_cooldown_minutes, 120)
        bad = Path(tempfile.mkdtemp()) / "epsilon.json"
        bad.write_text(json.dumps({"suggestion_cooldown_minutes": 5000}), encoding="utf-8")
        with self.assertRaises(ValueError):
            Settings.load(bad)

    def test_spoken_phrases_fit_the_voice_cache(self):
        self.assertTrue(all(len(p) <= speech.Speech.CACHE_MAX_CHARS for p in sc.PHRASES.values()))
        for power in sc.POWER:
            self.assertIn("confirm_" + power, sc.PHRASES)
            self.assertIn("confirm_close_then_" + power, sc.PHRASES)


class GateTests(unittest.TestCase):
    def test_standby_vocabulary_english_and_tagalog(self):
        for said in ("let's play some music", "pause the video", "next song", "turn it up", "louder please",
                     "patugtog ka nga", "lakasan mo", "hinaan mo yung volume", "i-play mo yung video",
                     "isara mo lahat ng nakabukas tapos i-shutdown mo", "lock the computer", "restart the pc"):
            self.assertTrue(sc.standby_capable(said), said)
        for said in ("what's the weather tomorrow", "who won the game last night", "open my email",
                     "remind me to call the bank"):
            self.assertFalse(sc.standby_capable(said), said)

    def test_strip_name(self):
        self.assertEqual(sc.strip_name("Hey Epsilon, play some music."), "play some music")
        self.assertEqual(sc.strip_name("epsilon"), "")


class IntentTests(unittest.TestCase):
    def test_validate_orders_and_bounds_steps(self):
        steps = sc.validate({"steps": [{"action": "close_all_windows", "value": "x"},
                                       {"action": "shutdown", "value": "now"}], "escalate": False})
        self.assertEqual(steps, [{"action": "close_all_windows", "value": ""}, {"action": "shutdown", "value": ""}])
        self.assertTrue(sc.needs_confirmation(steps))
        self.assertEqual(sc.confirmation_phrase(steps), "confirm_close_then_shutdown")
        self.assertEqual(sc.validate({"steps": [{"action": "volume_set", "value": "set it to 250"}]}),
                         [{"action": "volume_set", "value": "100"}])
        self.assertEqual(sc.validate({"steps": [{"action": "volume_up", "value": ""}]}),
                         [{"action": "volume_up", "value": "10"}])
        self.assertFalse(sc.needs_confirmation([{"action": "media_pause", "value": ""}]))

    def test_validate_rejects_what_it_cannot_run_safely(self):
        self.assertIsNone(sc.validate({"steps": [], "escalate": True}))
        self.assertIsNone(sc.validate({"steps": [{"action": "delete_file", "value": "x"}], "escalate": False}))
        self.assertIsNone(sc.validate({"steps": [{"action": "shutdown", "value": ""},
                                                 {"action": "media_play", "value": ""}], "escalate": False}))
        self.assertIsNone(sc.validate({"steps": [{"action": "shutdown", "value": ""},
                                                 {"action": "restart", "value": ""}], "escalate": False}))
        self.assertIsNone(sc.validate({"steps": [{"action": "volume_set", "value": "loud"}], "escalate": False}))

    def test_actions_come_before_the_escalate_decision(self):
        # Ollama emits schema keys alphabetically; with "escalate" first the model refused "skip this song" (live check)
        self.assertEqual(sorted(sc.SCHEMA["properties"]), ["actions", "escalate"])
        self.assertTrue(all(next(iter(answer)) == "actions" for _, answer in sc.EXAMPLES))

    def test_parse_intent_is_one_unloading_structured_call(self):
        sent = {}

        def fake_urlopen(request, timeout):
            sent.update(json.loads(request.data))
            answer = {"steps": [{"action": "play_music", "value": "lo-fi"}], "escalate": False}
            return io.BytesIO(json.dumps({"message": {"content": json.dumps(answer)}}).encode())
        with patch("urllib.request.urlopen", fake_urlopen):
            steps = sc.parse_intent(Settings(), "play some lo-fi")
        self.assertEqual(steps, [{"action": "play_music", "value": "lo-fi"}])
        self.assertEqual(sent["keep_alive"], 0)
        self.assertEqual(sent["format"], sc.SCHEMA)
        self.assertEqual(sent["messages"][-1], {"role": "user", "content": "play some lo-fi"})
        examples = " ".join(m["content"] for m in sent["messages"])
        self.assertIn("patugtog", examples)  # Tagalog/Taglish few-shot examples


class HandleTests(unittest.TestCase):
    def run_handle(self, text, steps=None, speaker=(None, None, False), confidence=0.9, config=None):
        out = ListQueue()
        with patch.object(sc, "parse_intent", return_value=steps) as parse, \
                patch.object(sc, "identify", return_value=speaker), \
                patch.object(sc, "execute", return_value=([{"action": "x", "ok": True}], None)) as execute, \
                patch.object(sc, "whisper_text", return_value="epsilon patugtog ka nga") as whisper:
            sc.handle(config or Settings(), b"\0" * 3200, text, confidence, out)
        self.assertEqual(len(out), 1)
        return out[0], parse, execute, whisper

    def test_questions_escalate_without_calling_the_model(self):
        result, parse, execute, _ = self.run_handle("epsilon what's on my calendar")
        self.assertEqual(result["status"], "escalate")
        parse.assert_not_called()
        execute.assert_not_called()

    def test_safe_media_command_runs_immediately(self):
        result, parse, execute, _ = self.run_handle("epsilon let's play some music",
                                                    [{"action": "play_music", "value": ""}])
        self.assertEqual(result["status"], "done")
        parse.assert_called_once()
        self.assertEqual(parse.call_args.args[1], "let's play some music")
        execute.assert_called_once()

    def test_destructive_chain_waits_for_confirmation(self):
        steps = [{"action": "close_all_windows", "value": ""}, {"action": "shutdown", "value": ""}]
        result, _, execute, _ = self.run_handle("epsilon close all windows and shut down the pc", steps,
                                                speaker=("owner", 0.8, False))
        self.assertEqual(result["status"], "confirm")
        self.assertEqual(result["phrase"], "confirm_close_then_shutdown")
        self.assertEqual(result["steps"], steps)
        execute.assert_not_called()

    def test_destructive_needs_a_verified_owner_when_voice_id_is_on(self):
        steps = [{"action": "shutdown", "value": ""}]
        result, _, execute, _ = self.run_handle("epsilon shut down the pc", steps, speaker=("unknown", 0.5, False))
        self.assertEqual(result["status"], "refused")
        execute.assert_not_called()

    def test_any_voice_gets_basic_controls_but_not_power(self):
        # Dec 8 log: the owner's "play some music" scored as a guest (0.414) and was ignored
        result, _, execute, _ = self.run_handle("epsilon play music", [{"action": "play_music", "value": ""}],
                                                speaker=("guest", 0.1, False))
        self.assertEqual(result["status"], "done")
        execute.assert_called_once()
        result, _, execute, _ = self.run_handle("epsilon shut down", [{"action": "shutdown", "value": ""}],
                                                speaker=("guest", 0.1, False))
        self.assertEqual(result["status"], "refused")
        execute.assert_not_called()

    def test_misheard_command_gets_a_whisper_retry_before_escalating(self):
        out = ListQueue()
        answers = [None, [{"action": "play_music", "value": ""}]]
        with patch.object(sc, "parse_intent", side_effect=answers) as parse, \
                patch.object(sc, "identify", return_value=(None, None, False)), \
                patch.object(sc, "execute", return_value=([], None)), \
                patch.object(sc, "whisper_text", return_value="Epsilon, play some music."):
            sc.handle(Settings(), b"\0" * 3200, "hey epsilon place of music", 0.97, out)
        self.assertEqual(parse.call_args.args[1], "play some music")
        self.assertEqual(out[0]["status"], "done")

    def test_unclear_or_tagalog_audio_gets_a_whisper_pass(self):
        result, parse, _, whisper = self.run_handle("epsilon but to talk a nag", [{"action": "play_music", "value": ""}],
                                                    confidence=0.4)
        whisper.assert_called_once()
        self.assertEqual(parse.call_args.args[1], "patugtog ka nga")
        self.assertTrue(result["whisper"])
        self.assertEqual(result["status"], "done")

    def test_confirmed_chain_refuses_a_guest_and_runs_for_the_owner(self):
        steps = [{"action": "close_all_windows", "value": ""}, {"action": "shutdown", "value": ""}]
        for speaker, status in ((("guest", 0.2, True), "refused"), (("owner", 0.7, False), "done"),
                                ((None, None, False), "done")):
            out = ListQueue()
            with patch.object(sc, "identify", return_value=speaker), \
                    patch.object(sc, "execute", return_value=([], "shutting_down")) as execute:
                sc.run_confirmed(Settings(), steps, b"\0" * 3200, out)
            self.assertEqual(out[0]["status"], status)
            self.assertEqual(execute.called, status == "done")


class ExecuteTests(unittest.TestCase):
    def test_volume_and_shutdown_without_force(self):
        with patch.object(sc, "_volume", return_value=40) as volume, \
                patch.object(sc, "_run", return_value=Mock(returncode=0)) as run, \
                patch.object(sc, "close_all_windows", return_value=3), patch.object(sc.time, "sleep"):
            results, phrase = sc.execute([{"action": "volume_up", "value": "10"},
                                          {"action": "close_all_windows", "value": ""},
                                          {"action": "shutdown", "value": ""}])
        volume.assert_called_once_with(change=10)
        run.assert_called_once_with(["shutdown", "/s", "/t", "15"])  # no /f: unsaved work can still stop it
        self.assertEqual(phrase, "shutting_down")
        self.assertTrue(all(r["ok"] for r in results))

    def test_a_failing_step_stops_the_chain(self):
        with patch.object(sc, "close_all_windows", side_effect=OSError), patch.object(sc, "_run") as run:
            results, phrase = sc.execute([{"action": "close_all_windows", "value": ""},
                                          {"action": "shutdown", "value": ""}])
        self.assertEqual(phrase, "failed")
        run.assert_not_called()
        self.assertEqual(len(results), 1)


class PassiveHelperTests(unittest.TestCase):
    def test_reply_verdicts(self):
        self.assertEqual(sc.reply_verdict("confirm", "confirm"), "yes")
        self.assertEqual(sc.reply_verdict("confirm", "yes"), None)  # destructive chains need the word confirm
        self.assertEqual(sc.reply_verdict("confirm", "cancel"), "no")
        self.assertEqual(sc.reply_verdict("confirm", "[unk]"), None)
        self.assertEqual(sc.reply_verdict("reminder", "yes please"), "yes")
        self.assertEqual(sc.reply_verdict("reminder", "sige"), "yes")
        self.assertEqual(sc.reply_verdict("reminder", "no thanks"), "no")
        self.assertEqual(sc.reply_verdict("reminder", "hindi na"), "no")

    def test_reminder_self_talk_english_and_tagalog(self):
        now = datetime(2026, 12, 8, 15, 0)
        self.assertEqual(sc.reminder_from("i shouldn't forget to call the bank in twenty minutes", now)[0],
                         "call the bank in twenty minutes")
        self.assertEqual(sc.reminder_from("i shouldn't forget to pay the electric bill in 20 minutes", now)[1], 20.0)
        what, minutes = sc.reminder_from("wag ko kalimutan bumili ng gatas bukas", now)
        self.assertEqual(what, "bumili ng gatas bukas")
        self.assertEqual(minutes, (datetime(2026, 12, 9, 9, 0) - now).total_seconds() / 60)
        self.assertEqual(sc.reminder_from("don't let me forget the laundry tonight", now)[1], 240.0)
        self.assertIsNone(sc.reminder_from("i never forget a face", now))
        self.assertIsNone(sc.reminder_from("i shouldn't forget it", now))

    def test_error_offer_needs_a_developer_app(self):
        self.assertTrue(sc.troubleshooting("why isn't this working", "code.exe"))
        self.assertTrue(sc.troubleshooting("bakit ayaw gumana nito", "windowsterminal.exe"))
        self.assertFalse(sc.troubleshooting("why isn't this working", "spotify.exe"))
        self.assertFalse(sc.troubleshooting("nice weather today", "code.exe"))

    def test_suggestion_topics(self):
        self.assertTrue(standby.similar("You could save your draft files to a synced folder.",
                                        "Maybe keep the draft files in a synced folder instead."))
        self.assertFalse(standby.similar("You could save your draft files to a synced folder.",
                                         "A short break might help with the headache."))


class SuggestionCooldownTests(unittest.TestCase):
    def call(self, reply, recent=()):
        said = queue.Queue()
        body = json.dumps({"message": {"content": json.dumps({"suggestion": reply})}}).encode()
        epoch = Mock()
        epoch.get_lock.return_value.__enter__ = Mock()
        epoch.get_lock.return_value.__exit__ = Mock(return_value=False)
        epoch.value = 1
        with patch("urllib.request.urlopen", return_value=io.BytesIO(body)) as urlopen, \
                patch("epsilon.speech.Speech") as voice:
            voice.return_value.busy.return_value = False
            standby.suggest_once(Settings(), "context", epoch, Mock(), recent, said, "Foreground app: VS Code.")
        system = json.loads(urlopen.call_args.args[0].data)["messages"][0]["content"]
        return said, voice, system

    def test_new_topic_is_spoken_and_reported(self):
        said, voice, system = self.call("You could keep the draft files in a synced folder.")
        self.assertEqual(said.get_nowait(), "You could keep the draft files in a synced folder.")
        voice.return_value.enqueue_sentence.assert_called_once()
        self.assertIn("VS Code", system)

    def test_same_topic_within_cooldown_stays_silent(self):
        recent = ("Maybe keep the draft files in a synced folder.",)
        said, voice, system = self.call("You could keep the draft files in a synced folder.", recent)
        self.assertTrue(said.empty())
        voice.assert_not_called()
        self.assertIn("draft files", system)


class RuntimeCommandTests(unittest.TestCase):
    def test_wake_up_and_questions_keep_the_normal_wake(self):
        runtime = supervisor()
        runtime._command_rec = FakeRecognizer([vosk_result("epsilon what's on my calendar today")], every=10**9)
        self.assertFalse(runtime._standby_command("epsilon", [b"\0" * 960] * 5))
        self.assertFalse(runtime._standby_command("wake up", [b"\0" * 960] * 5))
        runtime.ctx.Process.assert_not_called()

    def test_standby_request_starts_the_disposable_command_process(self):
        runtime = supervisor()
        runtime._command_rec = FakeRecognizer([vosk_result("epsilon play some music")], every=10**9)
        frames = [b"\1" * 960] * 5
        self.assertTrue(runtime._standby_command("epsilon", frames))
        target = runtime.ctx.Process.call_args.kwargs["target"]
        args = runtime.ctx.Process.call_args.kwargs["args"]
        self.assertIs(target, sc.handle)
        self.assertEqual(args[1], b"".join(frames))
        self.assertEqual(args[2], "epsilon play some music")
        runtime.ctx.Process.return_value.start.assert_called_once()
        self.assertEqual(runtime.mode, "standby")
        self.assertIsNone(runtime.process)  # the GPU worker never started

    def test_pause_after_the_name_still_runs_a_standby_command(self):
        # Dec 8 log: "Epsilon ... play some music" woke the full assistant because Vosk ended after the name
        runtime = supervisor()
        runtime._command_rec = Mock()
        runtime._command_rec.AcceptWaveform.side_effect = [False, False, True]
        runtime._command_rec.PartialResult.return_value = json.dumps({"partial": "play"})
        runtime._command_rec.Result.return_value = json.dumps({"text": "play some music"})
        runtime._standby_command = Mock(return_value=True)
        runtime._wake = Mock()
        self.assertTrue(runtime._can_follow("epsilon"))
        self.assertFalse(runtime._can_follow("wake up"))
        now = time.monotonic()
        runtime._wake_tail = {"matched": "epsilon", "frames": [b"name"], "until": now + 1, "speaking": False}
        for i in range(3):
            runtime._follow_wake(b"cmd", now + 0.1 * i)
        runtime._standby_command.assert_called_once_with("epsilon", [b"name", b"cmd", b"cmd", b"cmd"])
        runtime._wake.assert_not_called()
        self.assertIsNone(runtime._wake_tail)

    def test_bare_name_then_silence_wakes(self):
        runtime = supervisor()
        runtime._command_rec = Mock()
        runtime._command_rec.AcceptWaveform.return_value = False
        runtime._command_rec.PartialResult.return_value = json.dumps({"partial": ""})
        runtime._standby_command = Mock()
        replayed = []
        runtime._wake = Mock(side_effect=lambda: setattr(runtime, "mode", "loading"))
        runtime._audio = Mock(side_effect=replayed.append)
        now = time.monotonic()
        runtime._wake_tail = {"matched": "epsilon", "frames": [b"name"], "until": now + 1, "speaking": False}
        runtime._follow_wake(b"quiet", now + 0.5)
        runtime._wake.assert_not_called()
        runtime._follow_wake(b"quiet", now + 1.1)
        runtime._wake.assert_called_once()
        runtime._standby_command.assert_not_called()
        self.assertEqual(replayed, [b"name", b"quiet", b"quiet"])

    def test_misheard_name_is_dropped_by_position(self):
        runtime = supervisor()
        runtime._command_rec = FakeRecognizer([vosk_result("hey absalom make the music softer for the meeting")],
                                              every=10**9)
        self.assertTrue(runtime._standby_command("hey epsilon", [b"\1" * 960] * 5))
        self.assertEqual(runtime.ctx.Process.call_args.kwargs["args"][2],
                         "hey epsilon make the music softer for the meeting")
        # Phase 12: an unmistakable command after a misheard name takes the instant path with the same text
        runtime = supervisor()
        runtime._command_rec = FakeRecognizer([vosk_result("hey absalom turn the volume down")], every=10**9)
        with patch.object(sc, "run_quick") as quick:
            self.assertTrue(runtime._standby_command("hey epsilon", [b"\1" * 960] * 5))
            runtime._command["proc"].join(2)
        quick.assert_called_once()
        self.assertEqual(quick.call_args.args[2], "hey epsilon turn the volume down")
        runtime.ctx.Process.assert_not_called()

    def test_low_confidence_goes_to_the_process_for_a_whisper_pass(self):
        runtime = supervisor()
        runtime._command_rec = FakeRecognizer([vosk_result("epsilon but to talk a nag", conf=0.4)], every=10**9)
        self.assertTrue(runtime._standby_command("epsilon", [b"\1" * 960] * 5))

    def test_results_chime_speak_confirm_or_escalate(self):
        runtime = supervisor()
        process = Mock()
        process.is_alive.return_value = False
        runtime._say = Mock(side_effect=lambda text, then=None: then and then())
        runtime._grammar_recognizer = Mock(return_value="grammar")
        runtime._chime = Mock()
        command = {"proc": process, "frames": [b"a", b"b"], "tail": [b"c"], "confirmed": False}

        runtime._command_done(dict(command), {"status": "done", "phrase": None})
        runtime._chime.assert_called_once_with("done")

        steps = [{"action": "shutdown", "value": ""}]
        runtime._command_done(dict(command), {"status": "confirm", "phrase": "confirm_shutdown", "steps": steps})
        runtime._say.assert_called_with(sc.PHRASES["confirm_shutdown"], then=unittest.mock.ANY)
        self.assertEqual(runtime._listen_for["kind"], "confirm")
        self.assertEqual(runtime._listen_for["steps"], steps)
        runtime._grammar_recognizer.assert_called_with(sc.CONFIRM_GRAMMAR)

        runtime._listen_for = None
        replayed = []

        def wake():
            runtime.mode = "loading"
        runtime._wake = Mock(side_effect=wake)
        runtime._audio = Mock(side_effect=replayed.append)
        runtime._command_done(dict(command), {"status": "escalate"})
        runtime._wake.assert_called_once()
        self.assertEqual(replayed, [b"a", b"b", b"c"])

    def test_confirm_runs_the_chain_and_cancel_cancels(self):
        steps = [{"action": "close_all_windows", "value": ""}, {"action": "shutdown", "value": ""}]
        runtime = supervisor()
        runtime._listen_for = {"kind": "confirm", "rec": FakeRecognizer([vosk_result("confirm")], every=3),
                               "until": time.monotonic() + 10, "frames": [], "steps": steps}
        for _ in range(3):
            runtime._listen_reply(b"\2" * 960, time.monotonic())
        self.assertIsNone(runtime._listen_for)
        self.assertIs(runtime.ctx.Process.call_args.kwargs["target"], sc.run_confirmed)
        args = runtime.ctx.Process.call_args.kwargs["args"]
        self.assertEqual(args[1], steps)
        self.assertEqual(args[2], b"\2" * 960 * 3)  # the confirming voice is checked too
        self.assertTrue(runtime._command["confirmed"])

        runtime = supervisor()
        runtime._say = Mock()
        runtime._listen_for = {"kind": "confirm", "rec": FakeRecognizer([vosk_result("cancel")]),
                               "until": time.monotonic() + 10, "frames": [], "steps": steps}
        runtime._listen_reply(b"\2" * 960, time.monotonic())
        runtime._say.assert_called_once_with(sc.PHRASES["cancelled"])
        runtime.ctx.Process.assert_not_called()

    def test_unanswered_question_expires(self):
        runtime = supervisor()
        runtime._listen_for = {"kind": "confirm", "rec": FakeRecognizer([]), "until": time.monotonic() - 1,
                               "frames": [], "steps": []}
        runtime._listen_reply(b"\0" * 960, time.monotonic())
        self.assertIsNone(runtime._listen_for)
        runtime.ctx.Process.assert_not_called()

    def test_confirmed_failure_never_escalates(self):
        runtime = supervisor()
        runtime._say, runtime._wake = Mock(), Mock()
        process = Mock()
        process.is_alive.return_value = False
        runtime._command_done({"proc": process, "frames": [], "tail": [], "confirmed": True},
                              {"status": "error", "error": "OSError"})
        runtime._say.assert_called_once_with(sc.PHRASES["failed"])
        runtime._wake.assert_not_called()

    def test_poll_reports_a_crashed_process(self):
        runtime = supervisor()
        runtime._command_done = Mock()
        runtime._command_out = queue.Queue()
        process = Mock()
        process.is_alive.return_value = False
        runtime._command = {"proc": process, "frames": [], "tail": [], "started": time.monotonic(), "confirmed": False}
        runtime._next_reminder_check = time.monotonic() + 60
        runtime._poll_standby(time.monotonic())
        self.assertEqual(runtime._command_done.call_args.args[1]["status"], "error")


class PhoneStandbyTests(unittest.TestCase):
    def phone_runtime(self):
        runtime = supervisor()
        runtime.bridge = Mock()
        runtime._wake = Mock()
        return runtime

    def told(self, runtime):
        return [c.args[0]["text"] for c in runtime.bridge.send.call_args_list if c.args[0].get("type") == "transcript"]

    def test_typed_phone_command_runs_without_waking(self):
        runtime = self.phone_runtime()
        runtime._phone_command("phone_text", "play some music")
        runtime._wake.assert_not_called()
        kwargs = runtime.ctx.Process.call_args.kwargs
        self.assertIs(kwargs["target"], sc.handle)
        self.assertEqual(kwargs["args"][2], "play some music")
        self.assertTrue(kwargs["args"][-1])  # trusted: the paired phone skips voice ID
        process = Mock()
        process.is_alive.return_value = False
        runtime._command["proc"] = process
        runtime._chime = Mock()
        runtime._command_done(runtime._command, {"status": "done", "phrase": None,
                                                 "results": [{"action": "play_music", "message": "Resumed playback."}]})
        self.assertEqual(self.told(runtime), ["On it…", "Resumed playback."])
        runtime._chime.assert_not_called()  # the PC stays silent for phone requests

    def test_phone_requests_during_a_running_command_are_queued_not_lost(self):
        runtime = self.phone_runtime()
        runtime._phone_command("phone_text", "play some music")
        runtime._phone_command("phone_text", "turn it up")
        runtime._wake.assert_not_called()
        self.assertEqual(runtime.ctx.Process.call_count, 1)
        self.assertIn("Queued, sir.", self.told(runtime))
        runtime._command = None  # the first command finished
        runtime._next_reminder_check = time.monotonic() + 60
        with patch.object(sc, "run_quick") as quick:  # Phase 12: "turn it up" is instant (a thread, no process)
            runtime._poll_standby(time.monotonic())
            runtime._command["proc"].join(2)
        self.assertEqual(runtime.ctx.Process.call_count, 1)
        self.assertEqual(quick.call_args.args[0], [{"action": "volume_up", "value": "10"}])
        self.assertEqual(quick.call_args.args[2], "turn it up")
        self.assertEqual(runtime._command["phone"], {"text": "turn it up"})

    def test_phone_questions_still_wake_the_full_assistant(self):
        runtime = self.phone_runtime()
        runtime._phone_command("phone_text", "what's on my calendar today")
        runtime._wake.assert_called_once()
        runtime.ctx.Process.assert_not_called()

    def test_phone_push_to_talk_command(self):
        runtime = self.phone_runtime()
        runtime._command_rec = FakeRecognizer([vosk_result("pause the video")], every=10**9)
        with patch.object(sc, "run_quick") as quick:  # Phase 12: an instant command, no process
            runtime._phone_utterance(b"\1" * 9600, None, {"origin": "phone"})
            runtime._command["proc"].join(2)
        runtime._wake.assert_not_called()
        self.assertEqual(quick.call_args.args[2], "pause the video")
        self.assertEqual(runtime._command["phone"]["audio"], b"\1" * 9600)
        # a command that still needs the model keeps the disposable process
        runtime = self.phone_runtime()
        runtime._command_rec = FakeRecognizer([vosk_result("play the video from youtube")], every=10**9)
        runtime._phone_utterance(b"\1" * 9600, None, {"origin": "phone"})
        self.assertEqual(runtime.ctx.Process.call_args.kwargs["args"][2], "play the video from youtube")

    def test_phone_wake_up_and_unclear_audio_wake_immediately(self):
        # Dec 8 12:00 log: a phone "wake up" heard at 0.48 confidence waited 7 s on CPU Whisper before waking
        for heard, conf in (("wake up", 0.95), ("i a pay non", 0.48), ("play some music", 0.5)):
            runtime = self.phone_runtime()
            runtime._command_rec = FakeRecognizer([vosk_result(heard, conf)], every=10**9)
            runtime._phone_utterance(b"\1" * 9600, None, {"origin": "phone"})
            runtime._wake.assert_called_once()
            runtime.ctx.Process.assert_not_called()

    def test_phone_requests_skip_the_slow_cpu_whisper_passes(self):
        out = ListQueue()
        with patch.object(sc, "parse_intent", return_value=None), patch.object(sc, "whisper_text") as whisper:
            sc.handle(Settings(), b"\1" * 32000, "stop the music", 0.4, out, (), True)
        whisper.assert_not_called()
        self.assertEqual(out[0]["status"], "escalate")

    def handsfree_runtime(self, wake_result, free_text):
        runtime = self.phone_runtime()
        runtime._phone_wake_rec = FakeRecognizer([wake_result], every=10**9)
        runtime._command_rec = FakeRecognizer([vosk_result(free_text), vosk_result(free_text)], every=10**9)
        runtime._phone_utterance = Mock()
        return runtime

    def test_handsfree_in_standby_only_reacts_to_its_name(self):
        # Dec 8: hands-free phone audio was dropped entirely while in standby
        runtime = self.handsfree_runtime(vosk_result("[unk] [unk]"), "we should get dinner later")
        runtime._phone_addressed(b"\1" * 32000)
        runtime._phone_utterance.assert_not_called()
        runtime._wake.assert_not_called()

        runtime = self.handsfree_runtime(vosk_result("epsilon [unk] [unk] [unk]"), "epsilon play some music")
        runtime._phone_addressed(b"\1" * 32000)
        runtime._phone_utterance.assert_called_once()
        self.assertEqual(runtime._phone_utterance.call_args.args[2]["origin"], "phone")
        runtime._wake.assert_not_called()

        for said in ("wake up", "epsilon"):
            runtime = self.handsfree_runtime(vosk_result(said), said)
            runtime._phone_addressed(b"\1" * 32000)
            runtime._wake.assert_called_once()
            runtime._phone_utterance.assert_not_called()

    def test_handsfree_frames_are_segmented_in_standby(self):
        runtime = self.phone_runtime()
        runtime._command_rec = object()
        runtime._phone_vad = Mock()
        runtime._phone_vad.is_speech.return_value = True
        runtime._phone_segmenter = Mock()
        runtime._phone_segmenter.feed.side_effect = [(True, None), (False, b"utterance")]
        runtime._phone_addressed = Mock()
        runtime._phone_handsfree = True
        runtime._phone_input(("audio", b"\1" * 1920))
        runtime._phone_addressed.assert_called_once_with(b"utterance")

    def test_destructive_phone_command_confirms_on_the_phone(self):
        runtime = self.phone_runtime()
        runtime._say = Mock()
        steps = [{"action": "shutdown", "value": ""}]
        process = Mock()
        process.is_alive.return_value = False
        runtime._command_done({"proc": process, "phone": {"text": "shut down"}, "frames": [], "tail": []},
                              {"status": "confirm", "phrase": "confirm_shutdown", "steps": steps})
        self.assertIn("Type or say confirm", self.told(runtime)[-1])
        runtime._say.assert_not_called()
        runtime._phone_command("phone_text", "confirm")
        kwargs = runtime.ctx.Process.call_args.kwargs
        self.assertIs(kwargs["target"], sc.run_confirmed)
        self.assertEqual(kwargs["args"][1], steps)
        self.assertTrue(kwargs["args"][-1])

    def test_phone_cancel_and_escalation(self):
        runtime = self.phone_runtime()
        runtime._phone_confirm = {"steps": [{"action": "shutdown", "value": ""}], "until": time.monotonic() + 60}
        runtime._phone_command("phone_text", "cancel")
        self.assertEqual(self.told(runtime)[-1], "Cancelled, sir.")
        runtime.ctx.Process.assert_not_called()
        runtime._phone_command = Mock()
        process = Mock()
        process.is_alive.return_value = False
        runtime._command_done({"proc": process, "phone": {"text": "skip and text my brother"}, "frames": [], "tail": []},
                              {"status": "escalate"})
        runtime._phone_command.assert_called_once_with("phone_text", "skip and text my brother", quick=False)


class RuntimeOfferTests(unittest.TestCase):
    def offer_runtime(self, **settings):
        runtime = supervisor(**settings)
        runtime._say = Mock(side_effect=lambda text, then=None: then and then())
        runtime._grammar_recognizer = Mock(return_value=FakeRecognizer([vosk_result("yes")]))
        return runtime

    def test_reminder_offer_and_yes_saves_it(self):
        runtime = self.offer_runtime()
        runtime._overheard(time.monotonic(), "i shouldn't forget to call the bank in twenty minutes", 9)
        runtime._say.assert_called_once_with(sc.PHRASES["reminder_offer"], then=unittest.mock.ANY)
        self.assertEqual(runtime._listen_for["kind"], "reminder")
        runtime.ctx.Process.assert_not_called()  # no suggestion on top of the offer
        runtime._say.reset_mock()
        with patch("epsilon.storage.Reminders") as reminders:
            runtime._listen_reply(b"\0" * 960, time.monotonic())
        reminders.return_value.add.assert_called_once_with("call the bank in twenty minutes", 20.0)
        runtime._say.assert_called_once_with(sc.PHRASES["reminder_saved"])

    def test_same_reminder_is_not_offered_twice(self):
        runtime = self.offer_runtime()
        now = time.monotonic()
        self.assertTrue(runtime._offer(now, "i shouldn't forget to water the plants"))
        runtime._listen_for = None
        self.assertFalse(runtime._offer(now + 30, "i shouldn't forget to water the plants"))

    def test_error_offer_in_an_editor_wakes_into_vision(self):
        runtime = self.offer_runtime()
        runtime._wake_request = Mock()
        with patch.object(sc, "foreground_app", return_value="code.exe"):
            self.assertTrue(runtime._offer(time.monotonic(), "why isn't this working"))
        runtime._say.assert_called_once_with(sc.PHRASES["error_offer"], then=unittest.mock.ANY)
        runtime._listen_reply(b"\0" * 960, time.monotonic())
        runtime._wake_request.assert_called_once_with("What is this error?", "mic")

    def test_unverified_yes_is_marked_for_the_worker(self):
        runtime = self.offer_runtime(voice_id_enabled=True)
        runtime._wake_request = Mock()
        runtime._answer({"kind": "error"}, "yes", [])
        runtime._wake_request.assert_called_once_with("What is this error?", "mic_unverified")

    def test_quiet_during_calls_and_fullscreen(self):
        runtime = self.offer_runtime()
        runtime.config.passive_quiet_apps = True
        with patch.object(sc, "quiet_reason", return_value="call (discord.exe)"):
            self.assertFalse(runtime._offer(time.monotonic(), "i shouldn't forget to call the bank"))
            runtime._overheard(time.monotonic(), "we should probably back up these photos somewhere safe", 9)
        runtime._say.assert_not_called()
        runtime.ctx.Process.assert_not_called()

    def test_suggestion_gets_context_and_recent_topics(self):
        runtime = self.offer_runtime()
        now = time.monotonic()
        runtime._suggested.append((now - 60, "Keep the draft files in a synced folder."))
        runtime._suggested.append((now - 3 * 3600, "An old suggestion."))
        with patch.object(sc, "situation", return_value="Foreground app: Word. Local time: Monday 09:00 PM."):
            runtime._overheard(now, "i keep losing my draft files every single time", 9)
        args = runtime.ctx.Process.call_args.kwargs["args"]
        self.assertEqual(args[4], ("Keep the draft files in a synced folder.",))
        self.assertIn("Word", args[6])

    def test_due_reminder_wakes_once(self):
        runtime = supervisor()
        runtime._wake = Mock()
        due = [{"id": "r1", "text": "stretch", "trigger_time": time.time() - 30}]
        old = [{"id": "r0", "text": "old", "trigger_time": time.time() - 3 * 86400}]
        with patch("epsilon.storage.Reminders") as reminders:
            reminders.return_value.due.return_value = old
            reminders.return_value.next_trigger.return_value = None  # Phase 12: the next check is planned from it
            runtime._check_reminders()
            runtime._wake.assert_not_called()
            reminders.return_value.due.return_value = old + due
            runtime._check_reminders()
            runtime._check_reminders()
        runtime._wake.assert_called_once()


class AwakeMusicTests(unittest.TestCase):
    def test_plays_some_music_is_an_instant_media_command(self):
        from test_dec7_fixes import make_brain
        for said in ("plays some music.", "play some music", "Could you play some music please"):
            with tempfile.TemporaryDirectory() as tmp:
                brain = make_brain(tmp)
                with patch("epsilon.brain.desktop.control_media", return_value="Playing.") as media:
                    self.assertTrue(brain._quick(said, 1, time.monotonic()), said)
                media.assert_called_once_with("play")


class VoiceCacheTests(unittest.TestCase):
    def test_supervisor_finds_the_workers_cached_phrase(self):
        config = Settings(tts_backend="kokoro")
        folder = Path(tempfile.mkdtemp())
        stub = type("S", (), {"voice_key": speech.voice_key(config), "cache_dir": folder})()
        path = speech.Speech._cache_path(stub, "Reminder saved, sir.")
        np.save(path, np.ones(240, dtype=np.float32))
        with patch.object(speech, "CACHE_DIR", folder):
            samples, rate = speech.cached_phrase(config, "Reminder saved, sir.")
            self.assertIsNone(speech.cached_phrase(config, "Never synthesized."))
        self.assertEqual((len(samples), rate), (240, 24000))


if __name__ == "__main__":
    unittest.main()
