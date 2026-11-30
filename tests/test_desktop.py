import unittest
from unittest.mock import patch
from epsilon import desktop


class DesktopTests(unittest.TestCase):
    def test_spoken_compound_numbers(self):
        self.assertEqual(desktop._extract_number("twenty five"), 25)
        self.assertEqual(desktop._extract_number("one hundred"), 100)
        self.assertEqual(desktop._extract_number("seventeen"), 17)
        self.assertEqual(desktop._extract_number("1.5"), 1.5)

    def test_existing_volume_command_dispatch(self):
        with patch.object(desktop, "set_system_volume", return_value="Volume set") as action:
            result = desktop.DesktopRouter()._try_execute_desktop_command("set volume to twenty five percent")
            action.assert_called_once_with(25)
            self.assertEqual(result, "Volume set")

    def test_existing_literal_typing_dispatch(self):
        with patch.object(desktop, "type_text", return_value="Typed") as action:
            desktop.DesktopRouter()._try_execute_desktop_command("type hello world")
            action.assert_called_once_with("hello world")

    def test_stale_screen_coordinates_are_not_clicked(self):
        with patch.object(desktop, "_ui_elements_cache", {"1": {"x": 0, "y": 0}}), \
                patch.object(desktop, "_ui_scan_time", 0):
            self.assertIn("stale", desktop.click_element("1"))
