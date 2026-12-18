"""Phase 5: smart end-of-turn detection and voice ID (owner vs guest permissions)."""
import importlib.util
import multiprocessing as mp
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import numpy as np
from epsilon import speaker_id, turn
from epsilon.core import Segmenter, Settings


def tone(seconds, freq=220.0, level=0.2, seed=0):
    t = np.arange(int(seconds * 16000)) / 16000
    noise = np.random.default_rng(seed).standard_normal(len(t)) * 0.01
    wave = level * np.sin(2 * np.pi * freq * t) * (1 + np.sin(2 * np.pi * 3 * t)) + noise
    return (np.clip(wave, -1, 1) * 32767).astype(np.int16)


class TurnFeatureTests(unittest.TestCase):
    def test_prepare_keeps_the_end_and_pads_the_start(self):
        short = turn.prepare(np.ones(16000, dtype=np.float32))
        self.assertEqual(len(short), 128000)
        self.assertLess(short[0], short[-1], "silence first, speech last")
        ramp = np.arange(200000, dtype=np.float32)
        kept = turn.prepare(ramp)
        self.assertAlmostEqual(float(kept.mean()), 0.0, places=4)
        self.assertGreater(kept[-1], kept[0])

    def test_mel_filters_are_slaney_triangles(self):
        filters = turn.mel_filters()
        self.assertEqual(filters.shape, (201, 80))
        self.assertTrue((filters >= 0).all())
        self.assertTrue((filters.max(axis=0) > 0).all(), "every mel band covers some FFT bins")

    @unittest.skipUnless(importlib.util.find_spec("transformers"), "transformers not installed")
    def test_matches_whisper_feature_extractor(self):
        from transformers import WhisperFeatureExtractor
        pcm = tone(3.3)
        samples = pcm.astype(np.float32) / 32768.0
        padded = np.pad(samples, (128000 - len(samples), 0))
        reference = WhisperFeatureExtractor(chunk_length=8)(
            padded, sampling_rate=16000, return_tensors="np", do_normalize=True).input_features
        mine = turn.features(pcm.tobytes())
        self.assertEqual(mine.shape, (1, 80, 800))
        self.assertLess(float(np.abs(reference - mine).max()), 1e-3)

    @unittest.skipUnless(turn.MODEL_PATH.is_file(), "smart-turn model not downloaded")
    def test_real_model_gives_a_probability(self):
        detector = turn.TurnDetector()
        value = detector.probability(tone(2.0).tobytes())
        self.assertTrue(0.0 <= value <= 1.0)
        self.assertIsNone(detector.complete(tone(0.1).tobytes()), "too short to judge")

    def test_disabled_or_missing_model_means_no_detector(self):
        self.assertIsNone(turn.load(Settings()))
        with patch.object(turn, "MODEL_PATH", Path("missing.onnx")):
            self.assertIsNone(turn.load(Settings(smart_turn_detection=True)))


class FakeDetector:
    fast_ms, slow_ms = 350, 1500

    def __init__(self, verdict):
        self.verdict, self.calls = verdict, 0

    def complete(self, pcm):
        self.calls += 1
        return self.verdict


class SegmenterTurnTests(unittest.TestCase):
    def silence_until_end(self, detector, silence_ms=900):
        segmenter = Segmenter(Settings(silence_ms=silence_ms), detector)
        voice, quiet = b"\x10\x00" * 480, b"\x00\x00" * 480
        for _ in range(20):
            segmenter.feed(voice, True)
        for frame in range(1, 200):
            _, audio = segmenter.feed(quiet, False)
            if audio:
                return frame * 30, segmenter
        return None, segmenter

    def test_finished_sentence_ends_quickly(self):
        waited, segmenter = self.silence_until_end(FakeDetector(True))
        self.assertEqual(waited, 360)
        self.assertTrue(segmenter.last_verdict)

    def test_mid_thought_pause_waits_longer(self):
        detector = FakeDetector(False)
        waited, segmenter = self.silence_until_end(detector)
        self.assertEqual(waited, 1500)
        self.assertEqual(detector.calls, 1, "asked once per pause")
        self.assertIs(segmenter.last_verdict, False)

    def test_no_opinion_falls_back_to_the_fixed_timeout(self):
        self.assertEqual(self.silence_until_end(FakeDetector(None))[0], 900)
        self.assertEqual(self.silence_until_end(None)[0], 900)

    def test_speaking_again_asks_again(self):
        detector = FakeDetector(False)
        segmenter = Segmenter(Settings(silence_ms=900), detector)
        voice, quiet = b"\x10\x00" * 480, b"\x00\x00" * 480
        for _ in range(10):
            segmenter.feed(voice, True)
        for _ in range(15):
            segmenter.feed(quiet, False)
        for _ in range(5):
            segmenter.feed(voice, True)
        for _ in range(15):
            segmenter.feed(quiet, False)
        self.assertEqual(detector.calls, 2)


class FbankTests(unittest.TestCase):
    def test_shapes_and_normalization(self):
        feats = speaker_id.features(tone(1.0).tobytes())
        self.assertEqual(feats.shape, (1, 98, 80))  # 1 + (16000 - 400) // 160
        self.assertLess(float(np.abs(feats.mean(axis=1)).max()), 1e-4, "mean-normalized per bin")
        self.assertEqual(speaker_id.fbank(np.zeros(100)).shape, (0, 80))

    def test_kaldi_mel_banks(self):
        banks = speaker_id.kaldi_mel_banks()
        self.assertEqual(banks.shape, (80, 257))
        self.assertEqual(float(banks[:, -1].max()), 0.0, "Nyquist column is zero")
        self.assertEqual(float(banks[:, 0].max()), 0.0, "nothing at DC (the low edge is 20 Hz)")


class FakeSession:
    def __init__(self, vector):
        self.vector = np.asarray(vector, dtype=np.float32)

    def run(self, outputs, inputs):
        return [self.vector[None, :]]


def fake_speaker(vector, owner=None, threshold=0.65, path=None):
    model = speaker_id.SpeakerID.__new__(speaker_id.SpeakerID)
    model.session, model.input, model.threshold = FakeSession(vector), "feats", threshold
    model.owner = None if owner is None else np.asarray(owner, dtype=np.float32)
    model.owner_path = Path(path or "unused.npy")
    return model


class VoiceIdTests(unittest.TestCase):
    CLIP = tone(1.5).tobytes()

    def test_owner_guest_and_unknown(self):
        owner = np.eye(256)[0]
        self.assertEqual(fake_speaker(owner + 0.1 * np.eye(256)[1], owner).identify(self.CLIP)[0], "owner")
        self.assertEqual(fake_speaker(np.eye(256)[1], owner).identify(self.CLIP), ("guest", 0.0))
        self.assertEqual(fake_speaker(owner, owner).identify(tone(0.2).tobytes()), ("unknown", None), "too short")
        self.assertEqual(fake_speaker(owner, None).identify(self.CLIP), ("unknown", None), "nobody enrolled")

    def test_short_clip_borderline_is_unknown_and_silence_is_trimmed(self):
        owner = np.eye(256)[0]
        # Cosine similarity ~0.50 with threshold 0.58: borderline on a 1.2s clip -> unknown (not guest),
        # but on a 2.5s clip -> guest; genuinely different voice (0.10) on 1.2s -> still guest.
        borderline = 0.50 * owner + np.sqrt(1 - 0.50 ** 2) * np.eye(256)[1]
        different = 0.10 * owner + np.sqrt(1 - 0.10 ** 2) * np.eye(256)[1]
        short = tone(1.2).tobytes()
        long_ = tone(2.5).tobytes()
        self.assertEqual(fake_speaker(borderline, owner, threshold=0.58).identify(short)[0], "unknown")
        self.assertEqual(fake_speaker(borderline, owner, threshold=0.58).identify(long_)[0], "guest")
        self.assertEqual(fake_speaker(different, owner, threshold=0.58).identify(short)[0], "guest")
        # Leading + trailing silence is trimmed before embedding (segmenter pre-roll + silence tail).
        silence = np.zeros(16000, dtype=np.int16).tobytes()
        padded = silence + short + silence
        seen_frames = []
        model = fake_speaker(borderline, owner, threshold=0.58)
        def record_run(outputs, inputs):
            seen_frames.append(next(iter(inputs.values())).shape[1])
            return [borderline[None, :]]
        model.session.run = record_run
        speaker, _ = model.identify(padded)
        self.assertEqual(speaker, "unknown", "trimmed speech is 1.2s, not 3.2s")
        self.assertLess(seen_frames[0], 150, "silence padding was stripped before embedding")

    def test_speaker_tracker_inherits_recent_confident_speaker(self):
        tracker = speaker_id.SpeakerTracker(window=60.0)
        self.assertEqual(tracker.resolve("unknown", now=10.0), "mic_unverified")
        self.assertEqual(tracker.resolve("owner", now=20.0), "mic")
        self.assertEqual(tracker.resolve("unknown", now=50.0), "mic_inherited")
        self.assertEqual(tracker.resolve("unknown", now=85.0), "mic_unverified", "window expired")
        self.assertEqual(tracker.resolve("guest", now=90.0), "guest")
        self.assertEqual(tracker.resolve("unknown", now=100.0), "guest")

    def test_enrollment_saves_a_unit_print(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "voices" / "owner_embedding.npy"
            model = fake_speaker(np.ones(256), path=path)
            scores = model.enroll([self.CLIP, self.CLIP])
            self.assertEqual(scores, [1.0, 1.0])
            saved = np.load(path)
            self.assertAlmostEqual(float(np.linalg.norm(saved)), 1.0, places=5)
            with self.assertRaises(ValueError):
                model.enroll([self.CLIP])

    @unittest.skipUnless(speaker_id.MODEL_PATH.is_file(), "voice ID model not downloaded")
    def test_real_model_embeds_quickly(self):
        model = speaker_id.SpeakerID(owner_path=Path("missing.npy"))
        started = time.perf_counter()
        print_ = model.embed(tone(3.0).tobytes())
        self.assertEqual(print_.shape, (256,))
        self.assertAlmostEqual(float(np.linalg.norm(print_)), 1.0, places=4)
        self.assertLess(time.perf_counter() - started, 2.0)


class GuestPermissionTests(unittest.TestCase):
    def brain(self, speaker):
        from epsilon.brain import Brain
        brain = Brain.__new__(Brain)
        brain.speaker = speaker
        brain.epoch = mp.get_context("spawn").Value("i", 1)
        brain.turn = 1
        brain.tts = Mock()
        brain.emit = Mock()
        return brain

    def test_turn_source_sets_the_speaker(self):
        brain = self.brain("owner")
        brain.history, brain.pending_confirmation = [], None
        brain.commit_heard = Mock()
        seen = []
        brain._quick = lambda text, turn, started: seen.append(brain.speaker) or True
        for source in ("guest", "mic_unverified", "mic_inherited", "mic", "text"):
            brain.process("hello there", 1, source)
        self.assertEqual(seen, ["guest", "unknown", "owner", "owner", "owner"])

    def test_only_the_owner_confirms(self):
        action = Mock(__name__="delete_file", return_value="Deleted.")
        for speaker, fresh, still_pending in (("guest", False, False), ("unknown", False, True),
                                              ("owner", False, True)):
            brain = self.brain(speaker)
            brain.speaker_fresh = fresh
            brain.pending_confirmation = (time.monotonic() + 30, action, (), {})
            self.assertTrue(brain._confirmation("confirm", 1))
            action.assert_not_called()
            self.assertEqual(brain.pending_confirmation is not None, still_pending)
        owner = self.brain("owner")
        owner.speaker_fresh = True
        owner.pending_confirmation = (time.monotonic() + 30, action, (), {})
        self.assertTrue(owner._confirmation("confirm", 1))
        action.assert_called_once()

    def test_guest_prompt_has_no_private_context(self):
        brain = self.brain("guest")
        brain.history = [{"role": "user", "content": "what do you know about me"}]
        brain.memory = Mock(**{"context_for.return_value": "SECRET EPISODE"})
        brain.room = None
        brain.agent = Mock(**{"context.return_value": {"last_goal": "SECRET GOAL"}})
        brain.config = Settings()
        with patch.object(type(brain), "_personal_facts", return_value=["SECRET FACT"]), \
                patch.object(type(brain), "_situation", return_value="It is noon."):
            system = brain._build_messages()[0]["content"]
            self.assertNotIn("SECRET", system)
            self.assertIn("guest", system)
            brain.speaker = "owner"
            owner_system = brain._build_messages()[0]["content"]
        self.assertIn("SECRET FACT", owner_system)
        self.assertIn("SECRET EPISODE", owner_system)

    def test_guest_tools_exclude_private_and_destructive(self):
        from epsilon.actions import GUEST_REFUSAL, WindowsEnvironment
        brain = self.brain("guest")
        brain.pending_confirmation = None
        env = WindowsEnvironment(brain)
        tools = env.tools(["google", "memory", "files"], Mock(state={}))
        self.assertFalse({"gmail_inbox", "calendar_events", "remember_fact", "get_clipboard", "delete_file",
                          "find_files"} & set(tools))
        self.assertIn("create_folder", tools)
        result = env.execute("delete_file", Mock(), {"name": "x"})
        self.assertEqual((result.ok, result.message), (False, GUEST_REFUSAL))
        brain.speaker = "owner"
        self.assertIn("gmail_inbox", env.tools(["google"], Mock(state={})))


if __name__ == "__main__":
    unittest.main()
