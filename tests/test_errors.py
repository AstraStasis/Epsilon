import unittest
from dataclasses import asdict
from epsilon.agent import Result


class ErrorBoundaryTests(unittest.TestCase):
    def test_raw_exception_is_preserved_only_as_diagnostic(self):
        raw = "I couldn't finish click: (-2147220991, 'provider failed')"
        result = Result(False, raw)
        self.assertNotIn("2147220991", result.message)
        self.assertEqual(result.diagnostic, raw)
        self.assertEqual(asdict(result)["code"], "ACTION_FAILED")

    def test_compiler_output_is_not_read_aloud(self):
        result = Result(False, "It didn't compile: C:\\private\\test.cpp:1:1: error: Hello")
        self.assertNotIn("private", result.message)
        self.assertIn("didn't compile", result.message)
        self.assertIn("private", result.diagnostic)
