import io
import json
from pathlib import Path
import queue
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import numpy as np
from epsilon.core import Settings
from epsilon.personaplex import FILES, PCMBuffer, preflight
from epsilon.runtime import Supervisor
from setup_personaplex import extract_voices


class PersonaPlexTests(unittest.TestCase):
    def runtime(self):
        runtime = Supervisor(Settings(voice_backend="personaplex"))
        runtime.mode = "awake"
        runtime.commands = queue.Queue(40)
        runtime._vad = SimpleNamespace(is_speech=lambda *args: True)
        return runtime

    def test_streams_during_playback_and_does_not_pause(self):
        runtime = self.runtime()
        runtime.speaking = True
        frame = b"\x00\x20"*480
        runtime._audio(frame)
        runtime._audio(bytes(960))
        self.assertEqual(runtime.commands.get_nowait()[::2], ("pcm", frame))
        self.assertEqual(runtime.commands.get_nowait()[2], bytes(960))
        self.assertFalse(runtime.playback_paused.is_set())
        self.assertEqual(runtime.capture_id.value, 0)

    def test_discards_microphone_during_loading(self):
        runtime = self.runtime()
        runtime.mode = "loading"
        runtime._audio(bytes(960))
        self.assertTrue(runtime.commands.empty())

    def test_input_backlog_stops_instead_of_dropping_audio(self):
        runtime = self.runtime()
        runtime.commands = queue.Queue(1)
        runtime.commands.put(("pcm", 0, bytes(960)))
        runtime._sleep = Mock()
        runtime._audio(bytes(960))
        runtime._sleep.assert_called_once()

    def test_spoken_standby_stops_session(self):
        runtime = self.runtime()
        runtime._duplex_control = SimpleNamespace(AcceptWaveform=lambda frame: True,
                                                  Result=lambda: '{"text":"standby"}')
        runtime._sleep = Mock()
        runtime._audio(bytes(960))
        runtime._sleep.assert_called_once()
        self.assertTrue(runtime.commands.empty())

    def test_missing_assets_do_not_load_torch(self):
        with tempfile.TemporaryDirectory() as temp:
            script = ("import sys; from epsilon.core import Settings; from epsilon.personaplex import preflight; "
                      f"print(preflight(Settings(personaplex_model_dir={temp!r}))); "
                      "assert 'torch' not in sys.modules and 'moshi' not in sys.modules")
            result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Missing PersonaPlex assets", result.stdout)

    def test_low_ram_prevents_loading(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in FILES:
                (root / name).touch()
            (root / "voices").mkdir()
            (root / "voices/NATF2.pt").touch()
            with patch("epsilon.personaplex.importlib.util.find_spec", return_value=True), \
                    patch("psutil.virtual_memory", return_value=SimpleNamespace(available=6*2**30)):
                self.assertIn("only 6.0 GB", preflight(Settings(personaplex_model_dir=temp)))

    def test_playback_buffer_preserves_order_and_bounds(self):
        buffer = PCMBuffer(max_samples=8)
        buffer.append(np.array([1, 2, 3], dtype=np.float32))
        buffer.append(np.array([4, 5], dtype=np.float32))
        np.testing.assert_array_equal(buffer.read(4), [1, 2, 3, 4])
        np.testing.assert_array_equal(buffer.read(3), [5, 0, 0])
        buffer.append(np.zeros(8))
        with self.assertRaises(RuntimeError):
            buffer.append(np.zeros(1))

    def test_voice_archive_cannot_write_outside_target(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp)/"voices.tgz"
            with tarfile.open(archive, "w:gz") as tar:
                for name in ("voices/NATF2.pt", "../../NATF0.pt", "../../evil.py"):
                    entry = tarfile.TarInfo(name)
                    entry.size = 3
                    tar.addfile(entry, io.BytesIO(b"abc"))
            target = Path(temp)/"voices"
            extract_voices(archive, target)
            self.assertEqual((target/"NATF2.pt").read_bytes(), b"abc")
            self.assertFalse((Path(temp)/"evil.py").exists())
            self.assertEqual(sorted(p.name for p in target.iterdir()), ["NATF0.pt", "NATF2.pt"])

    def test_invalid_backend_and_voice_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"settings.json"
            for data in ({"voice_backend":"bogus"}, {"personaplex_voice":"../bad.pt"}):
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    Settings.load(path)

    def test_failed_wake_does_not_replay_or_recurse(self):
        runtime = Supervisor(Settings(voice_backend="personaplex"))
        recognizer = Mock()
        recognizer.AcceptWaveform.return_value = True
        recognizer.Result.return_value = '{"text":"epsilon","result":[{"word":"epsilon","conf":1}]}'
        runtime._wake_recognizer = recognizer
        runtime._wake = Mock()  # Stays in standby, as a failed preflight does.
        runtime._audio(bytes(960))
        runtime._wake.assert_called_once()
        recognizer.Reset.assert_called_once()
        self.assertEqual(runtime.mode, "standby")


if __name__ == "__main__":
    unittest.main()
