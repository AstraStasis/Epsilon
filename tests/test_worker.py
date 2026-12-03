"""Speech retention across VAD boundaries; no models, microphones or desktop actions."""
import unittest
from unittest.mock import patch
from epsilon.worker import SpeechFragments


class SpeechFragmentTests(unittest.TestCase):
    def test_several_segments_become_one_complete_request(self):
        fragments = SpeechFragments()
        with patch("epsilon.worker.time.monotonic", return_value=100):
            fragments.add("I am studying computer science", 7)
            fragments.add("and I have been using AI to code", 7)
            result = fragments.take("but I want to understand it better", 7)
        self.assertEqual(result, "I am studying computer science and I have been using AI to code but I want to understand it better")
        self.assertEqual(fragments.parts, [])

    def test_new_turn_and_expiry_discard_old_fragments(self):
        fragments = SpeechFragments()
        fragments.add("old command", 1, now=100)
        with patch("epsilon.worker.time.monotonic", return_value=101):
            self.assertEqual(fragments.take("new request", 2), "new request")
        fragments.add("old command", 2, now=100)
        with patch("epsilon.worker.time.monotonic", return_value=160):
            self.assertEqual(fragments.take("new request", 2), "new request")

    def test_rejected_noise_does_not_erase_a_valid_prefix(self):
        fragments = SpeechFragments()
        fragments.add("Please pause the music", 1)
        self.assertEqual(fragments.take("[silence]", 1), "Please pause the music")

    def test_stop_clear_discards_pending_command(self):
        fragments = SpeechFragments()
        fragments.add("open a browser", 1)
        fragments.clear()
        self.assertEqual(fragments.take("what time is it", 1), "what time is it")
