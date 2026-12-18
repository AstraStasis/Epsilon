"""Phase 1 (ducking, chimes) and Phase 6 (echo cancellation, recognition guardrails). No devices or models."""
from collections import defaultdict
import json
import multiprocessing as mp
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import numpy as np
from epsilon import audio_dsp
from epsilon.chimes import tone
from epsilon.core import Settings
from epsilon.ducking import Ducker


class FakeVolume:
    def __init__(self, level):
        self.level = level

    def GetMasterVolume(self):
        return self.level

    def SetMasterVolume(self, level, context):
        self.level = level


class FakeSession:
    def __init__(self, pid, name, level, instance=""):
        self.ProcessId = pid
        self.Process = Mock(**{"name.return_value": name}) if pid else None
        self.SimpleAudioVolume = FakeVolume(level)
        self.InstanceIdentifier = instance or f"{name}-{pid}"


class DuckingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.state = Path(self.folder.name) / "duck_state.json"
        self.spotify = FakeSession(100, "Spotify.exe", 0.8)
        self.own = FakeSession(42, "python.exe", 1.0)
        self.system = FakeSession(0, "", 1.0)
        self.sessions = [self.spotify, self.own, self.system]
        self.ducker = Ducker(level=0.2, sessions=lambda: self.sessions, pids=lambda: {42},
                             state_file=self.state, sleep=lambda s: None)

    def tearDown(self):
        self.folder.cleanup()

    def test_ducks_other_apps_but_never_epsilon_or_system_sounds(self):
        self.assertEqual(self.ducker.apply_duck(), 1)
        self.assertAlmostEqual(self.spotify.SimpleAudioVolume.level, 0.16)
        self.assertEqual(self.own.SimpleAudioVolume.level, 1.0)
        self.assertEqual(self.system.SimpleAudioVolume.level, 1.0)
        self.assertTrue(self.state.exists(), "crash-recovery record written while ducked")

    def test_restore_returns_original_volume_and_clears_record(self):
        self.ducker.apply_duck()
        self.ducker.apply_restore()
        self.assertAlmostEqual(self.spotify.SimpleAudioVolume.level, 0.8)
        self.assertFalse(self.state.exists())

    def test_user_adjustment_while_ducked_is_kept(self):
        self.ducker.apply_duck()
        self.spotify.SimpleAudioVolume.level = 0.5  # the user moved the slider meanwhile
        self.ducker.apply_restore()
        self.assertEqual(self.spotify.SimpleAudioVolume.level, 0.5)

    def test_reasons_are_reference_counted(self):
        self.ducker.duck("listening")
        self.ducker.duck("speaking")
        self.ducker.restore("listening")
        self.assertTrue(self.ducker.wanted, "playback still active: stay ducked")
        self.ducker.restore("speaking")
        self.assertFalse(self.ducker.wanted)

    def test_second_duck_does_not_compound(self):
        self.ducker.apply_duck()
        self.ducker.apply_duck()
        self.assertAlmostEqual(self.spotify.SimpleAudioVolume.level, 0.16)

    def test_recovers_volumes_left_ducked_by_a_crash(self):
        self.state.write_text(json.dumps([{"name": "Spotify.exe", "pid": 999, "original": 0.8, "target": 0.16}]))
        self.spotify.SimpleAudioVolume.level = 0.16
        self.assertEqual(self.ducker.recover(), 1)
        self.assertAlmostEqual(self.spotify.SimpleAudioVolume.level, 0.8)
        self.assertFalse(self.state.exists())

    def test_close_restores_without_a_running_thread(self):
        self.ducker.apply_duck()
        self.ducker.close()
        self.assertAlmostEqual(self.spotify.SimpleAudioVolume.level, 0.8)


class ChimeTests(unittest.TestCase):
    def test_cues_are_short_quiet_and_unknown_is_silent(self):
        for kind in ("wake", "hidden", "shown", "done", "alert", "phone"):
            samples = tone(kind, 24000)
            self.assertLess(len(samples) / 24000, 0.2, kind)
            self.assertLessEqual(float(np.max(np.abs(samples))), 0.121)
        self.assertEqual(tone("nope").size, 0)


class EchoAndLevelTests(unittest.TestCase):
    def test_echo_canceller_converges_and_keeps_near_end_voice(self):
        rng = np.random.default_rng(1)
        n = 16000 * 4
        reference = rng.standard_normal(n) * 0.1
        path = np.zeros(1200)
        path[600] = 0.5  # ~38 ms acoustic delay
        mic = np.convolve(reference, path)[:n]
        near = np.zeros(n)
        near[48000:56000] = 0.2 * np.sin(2 * np.pi * 200 * np.arange(8000) / 16000)
        mic = mic + near
        aec = audio_dsp.EchoCanceller()
        out = np.zeros(n)
        for i in range(0, n - 480 + 1, 480):
            out[i:i + 480] = aec.process_float(mic[i:i + 480], reference[i:i + 480])
        erle = 10 * np.log10(np.mean(mic[32000:48000] ** 2) / np.mean(out[32000:48000] ** 2))
        self.assertGreater(erle, 12)
        kept = np.sqrt(np.mean(out[48000:56000] ** 2)) / np.sqrt(np.mean(near[48000:56000] ** 2))
        self.assertGreater(kept, 0.8, "double talk must not cancel the user's own voice")

    def test_echo_canceller_passes_audio_through_when_nothing_plays(self):
        frame = (np.ones(480) * 1000).astype(np.int16).tobytes()
        self.assertEqual(audio_dsp.EchoCanceller().process(frame, np.zeros(480)), frame)

    def test_reference_buffer_stays_fresh_and_zero_fills(self):
        buffer = audio_dsp.ReferenceBuffer(max_backlog=480)
        buffer.write(np.arange(4800, dtype=np.float32))
        block = buffer.consume(480)
        self.assertEqual(block[0], 4800 - 960, "old backlog is skipped")
        buffer = audio_dsp.ReferenceBuffer()
        self.assertTrue(np.all(buffer.consume(480) == 0))

    def test_highpass_removes_rumble_and_keeps_voice_band(self):
        t = np.arange(16000) / 16000
        rumble = np.sin(2 * np.pi * 30 * t).astype(np.float32)
        voice = np.sin(2 * np.pi * 300 * t).astype(np.float32)
        self.assertLess(np.std(audio_dsp.highpass(rumble)), 0.05)
        self.assertGreater(np.std(audio_dsp.highpass(voice)), 0.65)

    def test_level_normalization_reaches_target_without_clipping(self):
        quiet = (0.05 * np.sin(2 * np.pi * 220 * np.arange(32000) / 16000)).astype(np.float32)  # ~-29 dBFS
        loud = audio_dsp.normalize_level(quiet)
        dbfs = 20 * np.log10(np.sqrt(np.mean(loud ** 2)))
        self.assertAlmostEqual(dbfs, -16, delta=1.0)
        whisper = (0.001 * np.sin(2 * np.pi * 220 * np.arange(32000) / 16000)).astype(np.float32)
        boosted = 20 * np.log10(np.sqrt(np.mean(audio_dsp.normalize_level(whisper) ** 2)))
        self.assertLess(boosted, -16 - 5, "gain is capped at +20 dB so noise isn't blown up")
        self.assertLess(np.max(np.abs(audio_dsp.normalize_level(np.ones(16000, np.float32) * 0.9))), 0.98)

    def test_noise_floor_raises_the_gate_in_a_noisy_room(self):
        floor = audio_dsp.NoiseFloor()
        self.assertEqual(floor.gate(0.004), 0.004)
        for _ in range(100):
            floor.add(0.01)
        self.assertAlmostEqual(floor.gate(0.004), 0.018)


class GuardrailTests(unittest.TestCase):
    def test_stock_hallucinations_dropped_only_without_voice(self):
        self.assertTrue(audio_dsp.is_hallucination("Thank you for watching!", voiced=0.1))
        self.assertTrue(audio_dsp.is_hallucination("Please subscribe to my channel.", voiced=0.9, logprob=-0.9))
        self.assertFalse(audio_dsp.is_hallucination("Thank you.", voiced=0.8, logprob=-0.2), "a real thanks")
        self.assertFalse(audio_dsp.is_hallucination("Open Chrome and search the weather", voiced=0.1))
        self.assertTrue(audio_dsp.is_hallucination(audio_dsp.WHISPER_PROMPT), "the decoding prompt echoed back")

    def test_strip_hallucinations_removes_trailing_youtube_outros(self):
        # Dec 6 log regression: Whisper appended a YouTube outro to a real spoken command.
        heard = "No, no, no. Open your notepad and kill the ping-pong. Thank you for watching, and don't forget to subscribe for more videos like this one."
        cleaned, stripped = audio_dsp.strip_hallucinations(heard)
        self.assertTrue(stripped)
        self.assertEqual(cleaned, "No, no, no. Open your notepad and kill the ping-pong.")
        self.assertEqual(audio_dsp.strip_hallucinations("Subtitles by the Amara.org community"), ("", 1))
        self.assertEqual(audio_dsp.strip_hallucinations("Thank you."), ("Thank you.", 0))

    def test_auto_audio_mode_device_classification(self):
        from epsilon.core import classify_output_device
        self.assertEqual(classify_output_device("Headphones (FANTECH WHG01)"), "headphones")
        self.assertEqual(classify_output_device("Headset Earphone (HyperX)"), "headphones")
        self.assertEqual(classify_output_device("Speakers (Logitech Z120)"), "speakers")
        self.assertEqual(classify_output_device("NVIDIA High Definition Audio HDMI Monitor"), "speakers")
        self.assertEqual(classify_output_device("Realtek Digital Output"), "speakers")

    def test_self_echo_through_speakers_needs_the_name(self):
        reply = "The weather today is sunny with a high of thirty degrees in Manila."
        verdict = audio_dsp.self_echo_verdict
        self.assertEqual(verdict("sunny with a high of thirty degrees", reply, echo_risk=True, require_name=True),
                         "not_addressed")
        self.assertEqual(verdict("Epsilon, stop", reply, echo_risk=True, require_name=True, control=True), "accept")
        self.assertEqual(verdict("sunny with a high of thirty degrees", reply, echo_risk=True, require_name=False), "echo")
        self.assertEqual(verdict("open spotify", reply, echo_risk=True, require_name=False), "accept")

    def test_headphone_bleed_is_dropped_but_real_speech_kept(self):
        reply = "I opened the settings page for your display."
        verdict = audio_dsp.self_echo_verdict
        self.assertEqual(verdict("opened the settings page for your display", reply, echo_risk=False,
                                 require_name=False), "echo")
        self.assertEqual(verdict("stop", reply, echo_risk=False, require_name=False, control=True), "accept")
        self.assertEqual(verdict("no wait close it", reply, echo_risk=False, require_name=False), "accept")


class SinkTests(unittest.TestCase):
    def speech(self, mode="follow_me", ready=True):
        from epsilon.speech import Speech
        speech = Speech.__new__(Speech)
        speech.config = Settings(audio_sink=mode)
        speech.sink_mode, speech.phone_ready = mode, ready
        speech.phone_out = queue.Queue()
        speech.origins = {}
        speech.lock = threading.Lock()
        speech.partial = {}
        speech.spoken_log = []
        return speech

    def test_follow_me_answers_on_the_requesting_device(self):
        speech = self.speech()
        from collections import OrderedDict
        speech.origins = OrderedDict()
        speech.set_origin(5, "phone")
        speech.set_origin(6, "pc")
        self.assertEqual(speech.sinks(5), {"phone"})
        self.assertEqual(speech.sinks(6), {"pc"})

    def test_explicit_modes_and_fallback_when_phone_is_gone(self):
        self.assertEqual(self.speech("both").sinks(1), {"pc", "phone"})
        self.assertEqual(self.speech("phone", ready=False).sinks(1), {"pc"}, "never go silent")


class SpeakerCaptureTests(unittest.TestCase):
    def test_speaker_playback_never_pauses_reply_and_flags_echo_risk(self):
        from epsilon.runtime import Supervisor
        runtime = Supervisor(Settings(audio_mode="speakers"))
        runtime.mode = "awake"
        runtime.commands = queue.Queue()
        runtime._vad = Mock()
        voice, silence = b"\x00\x60" * 480, b"\x00\x00" * 480
        runtime.speaking = True
        with patch("epsilon.runtime.time.monotonic", return_value=10):
            for _ in range(20):
                runtime._vad.is_speech.return_value = True
                runtime._audio(voice)
            for _ in range(25):
                runtime._vad.is_speech.return_value = False
                runtime._audio(silence)
        self.assertFalse(runtime.playback_paused.is_set(), "Epsilon keeps talking until the words are judged")
        self.assertEqual(runtime.capture_id.value, 0)
        kind, candidate, payload = runtime.commands.get_nowait()
        self.assertEqual(kind, "audio")
        self.assertTrue(payload["echo_risk"])
        self.assertTrue(payload["during_playback"])

    def test_headphone_capture_still_pauses_immediately(self):
        from epsilon.runtime import Supervisor
        runtime = Supervisor(Settings())
        runtime.mode = "awake"
        runtime.commands = queue.Queue()
        runtime._vad = Mock()
        runtime._vad.is_speech.return_value = True
        runtime.speaking = True
        for _ in range(6):
            runtime._audio(b"\x00\x60" * 480)
        self.assertTrue(runtime.playback_paused.is_set())
        self.assertEqual(runtime.capture_id.value, 1)


class ChimeQueueTests(unittest.TestCase):
    def test_chime_flows_through_the_speech_queue_without_entering_history(self):
        from epsilon.speech import Speech, CHIME_PREFIX
        speech = Speech.__new__(Speech)
        speech.config = Settings()
        speech.epoch = mp.get_context("spawn").Value("i", 1)
        speech.text, speech.audio = queue.Queue(), queue.Queue()
        speech.local = threading.local()
        speech.lock = threading.Lock()
        speech.pending, speech.delivered, speech.partial = defaultdict(int), defaultdict(list), {}
        speech.closed = threading.Event()
        speech.emit = lambda *a: None
        speech.rate = 24000
        speech.memory = None
        speech.enqueue_chime("done", 1)
        self.assertEqual(speech.text.get_nowait(), (1, CHIME_PREFIX + "done"))
        self.assertTrue(speech.busy(1))


if __name__ == "__main__":
    unittest.main()
