import queue
import unittest
from epsilon.core import Settings, advance
from epsilon.runtime import Supervisor


class WakeTests(unittest.TestCase):
    def test_wake_prefix_and_command_audio_survive_loading(self):
        runtime = Supervisor(Settings())
        class FakeWake:
            def AcceptWaveform(self, frame):
                return True
            def Result(self):
                return '{"text":"hey epsilon","result":[{"word":"hey","conf":1},{"word":"epsilon","conf":1}]}'
        class FakeVad:
            def is_speech(self, frame, rate):
                return any(frame)
        runtime._wake_recognizer = FakeWake()
        runtime._vad = FakeVad()
        runtime.commands = queue.Queue(4)
        def wake():
            runtime.mode = "loading"
            advance(runtime.epoch)
        runtime._wake = wake
        voice = b"\x00\x20"*480
        for _ in range(15):
            runtime._audio(voice)
        for _ in range(20):
            runtime._audio(b"\x00"*960)
        kind, turn, audio = runtime.commands.get_nowait()
        self.assertEqual(kind, "audio")
        self.assertEqual(turn, 1)
        self.assertEqual(runtime.epoch.value, 1)
        self.assertTrue(runtime.playback_paused.is_set())
        self.assertTrue(audio.startswith(voice*10))
        self.assertEqual(runtime.mode, "loading")

    def test_unrelated_speech_does_not_wake(self):
        runtime = Supervisor(Settings())
        class FakeWake:
            def AcceptWaveform(self, frame):
                return True
            def Result(self):
                return '{"text":"[unk]"}'
        runtime._wake_recognizer = FakeWake()
        runtime._audio(b"\0"*960)
        self.assertEqual(runtime.mode, "standby")

    def test_partial_wake_does_not_load_models(self):
        runtime = Supervisor(Settings())
        class FakeWake:
            def AcceptWaveform(self, frame):
                return False
            def PartialResult(self):
                return '{"partial":"epsilon"}'
        runtime._wake_recognizer = FakeWake()
        runtime._audio(b"\0"*960)
        self.assertEqual(runtime.mode, "standby")
