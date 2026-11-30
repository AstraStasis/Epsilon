import json
from pathlib import Path
import tempfile
import unittest
from epsilon.storage import Reminders, read_json, write_json


class ReminderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "reminders.json"
        self.reminders = Reminders(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_due_reminder_is_not_lost_before_delivery(self):
        write_json(self.path, [{"text": "tea", "trigger_time": 1, "done": False}])
        item = self.reminders.due()[0]
        self.assertEqual(len(self.reminders.due()), 1)
        self.reminders.delivered(item)
        self.assertEqual(self.reminders.due(), [])

    def test_list_and_cancel_one_reminder(self):
        self.reminders.add("tea", 1)
        self.reminders.add("meeting", 20)
        self.assertIn("1: tea", self.reminders.list())
        self.reminders.cancel("1")
        self.assertNotIn("tea", self.reminders.list())
        self.assertIn("meeting", self.reminders.list())

    def test_corrupt_storage_is_not_silently_replaced(self):
        self.path.write_text("bad json")
        with self.assertRaises(json.JSONDecodeError):
            self.reminders.add("tea", 1)
        self.assertEqual(self.path.read_text(), "bad json")

    def test_reject_negative_delays(self):
        self.assertIn("Please choose", self.reminders.add("tea", -3))
        self.assertFalse(self.path.exists())
