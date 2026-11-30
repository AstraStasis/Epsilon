"""Routing tests for compound commands and extended computer control (no real actions run)."""
import unittest
from unittest.mock import patch
from epsilon import desktop, computer


class Router(desktop.DesktopRouter):
    def __init__(self):
        self.composed = []

    def _compose_into(self, app_name, request):
        self.composed.append((app_name, request))
        return "composed"


class ComputerRoutingTests(unittest.TestCase):
    def route(self, text):
        router = Router()
        return router, router._try_execute_desktop_command(text)

    def test_open_document_and_write_essay(self):
        router, result = self.route("open document and write an essay about dogs and cats")
        self.assertEqual(result, "composed")
        self.assertEqual(router.composed, [("document", "an essay about dogs and cats")])

    def test_open_word_and_write(self):
        router, _ = self.route("Hey Epsilon, can you open word and write me a cover letter for a barista job")
        self.assertEqual(router.composed, [("word", "a cover letter for a barista job")])

    def test_bare_write_goes_to_new_document(self):
        router, _ = self.route("write an essay on the french revolution")
        self.assertEqual(router.composed, [("document", "an essay on the french revolution")])

    def test_write_in_target(self):
        router, _ = self.route("write a poem about rain in notepad")
        self.assertEqual(router.composed, [("notepad", "a poem about rain")])

    def test_compound_actions_run_in_order(self):
        calls = []
        with patch.object(desktop, "open_application", side_effect=lambda a: calls.append(("open", a)) or "Opened."), \
                patch.object(desktop, "set_system_volume", side_effect=lambda v: calls.append(("vol", v)) or "Vol."), \
                patch.object(desktop.time, "sleep"):
            _, result = self.route("open chrome and then set the volume to 30")
        self.assertEqual(calls, [("open", "chrome"), ("vol", 30)])
        self.assertIn("Opened.", result)

    def test_compound_with_unknown_clause_defers_to_planner(self):
        with patch.object(desktop, "open_application", return_value="Opened."), patch.object(desktop.time, "sleep"):
            _, result = self.route("frobnicate the widget and then open chrome")
        self.assertIsNone(result)

    def test_extended_routes(self):
        cases = {
            "take a screenshot": "take_screenshot",
            "turn on dark mode": "set_dark_mode",
            "open bluetooth settings": "open_settings_page",
            "snap the window to the left": "snap_window",
            "zoom in": "zoom",
            "cancel the shutdown": "cancel_shutdown",
            "shut down the computer": "shutdown_computer",
            "what's my ip address": "get_ip_address",
            "calculate 12 times 7": "calculate",
            "rename notes.txt to ideas": "rename_file",
            "what's on my clipboard": "get_clipboard",
            "new virtual desktop": "new_virtual_desktop",
        }
        for text, name in cases.items():
            with self.subTest(text=text), patch.object(computer, name, return_value="ok") as action:
                _, result = self.route(text)
                self.assertEqual(result, "ok")
                action.assert_called_once()

    def test_calculate(self):
        self.assertEqual(computer.calculate("12 times 7 plus 3"), "That's 87.")
        self.assertIn("couldn't", computer.calculate("__import__('os')"))

    def test_document_alias_resolves_to_editor(self):
        with patch.object(computer, "default_document_app", return_value="notepad"):
            self.assertEqual(desktop._resolve_writing_target("a new document"), "notepad")
        self.assertEqual(desktop._resolve_writing_target("microsoft word"), "word")


if __name__ == "__main__":
    unittest.main()
