import json
import unittest
from unittest.mock import Mock
from epsilon.core import Settings
from epsilon.runtime import Supervisor


class StandbySuggestionTests(unittest.TestCase):
    def test_one_shot_does_not_enter_conversation(self):
        cfg = Settings.load()
        self.assertFalse(cfg.passive_on_wake)
        cfg.passive_quiet_apps = False  # don't depend on whether a fullscreen app or a call is active right now
        cfg.standby_suggestions = True
        runtime = Supervisor(cfg)
        runtime.ctx = Mock()
        runtime._ambient_rec = Mock()
        runtime._ambient_rec.Result.return_value = json.dumps({
            "text": "I keep losing my draft files", "result": [{"conf": .95}] * 6})
        runtime._standby_listen(b"audio")
        runtime._standby_listen(b"audio")
        runtime.ctx.Process.assert_called_once()
        self.assertEqual(runtime.mode, "standby")
        self.assertIsNone(runtime.process)
        runtime._end_aside()
        runtime.ctx.Process.return_value.terminate.assert_called_once()
        self.assertFalse(runtime._ambient_context)
