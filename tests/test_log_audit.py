import unittest
from epsilon.log_audit import audit


class LogAuditTests(unittest.TestCase):
    def test_retained_and_missing_segments_are_distinguished_across_sessions(self):
        report = audit([
            " INFO session=one", "Speech segment candidate=1", "Speech segment candidate=2",
            "metric turn=1 {'candidate': 1, 'recognized': True}",
            "metric turn=1 {'retained_speech_fragment': 1}",
            " INFO session=two", "Speech segment candidate=1",
            "metric turn=1 {'tts_synthesis_ms': 11000}",
            "transcript turn=1 secret personal conversation",
            "tool_result turn=1 {'ok': False}",
        ])
        self.assertEqual(report['unaccounted_segments'], [dict(session=1, candidate=2), dict(session=2, candidate=1)])
        self.assertEqual(report['slow_synthesis'], 1)
        self.assertEqual(report['retained_fragments'], 1)
        self.assertEqual(report['failed_tools'], 1)
        self.assertNotIn('secret', str(report))
