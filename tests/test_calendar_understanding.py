import json
import unittest
from datetime import date
from epsilon.understanding import parse
from epsilon.agent import upcoming_dates


class CalendarUnderstandingTests(unittest.TestCase):
    def test_past_schedule_is_not_conversation_memory(self):
        raw = json.dumps({'route': 'memory', 'act': 'correction', 'clear': True,
                          'request': "I don't have access to your past Google Calendar entries."})
        text = 'What was my schedule yesterday based off Google Calendar?'
        result = parse(raw, text)
        self.assertEqual(result['route'], 'tool')
        self.assertEqual(result['request'], text)

    def test_actual_conversation_recall_stays_memory(self):
        text = 'What did we discuss about my schedule in our conversation?'
        result = parse(json.dumps({'route': 'memory', 'request': text}), text)
        self.assertEqual(result['route'], 'memory')

    def test_yesterday_crosses_year_boundary(self):
        self.assertEqual(upcoming_dates(date(2026, 1, 1))['yesterday'], 'Wednesday 2025-12-31')
