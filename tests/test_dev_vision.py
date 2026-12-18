"""Phase 4: cursor-crop vision, the clipboard hint and the read-only developer tools."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from epsilon import dev_tools, vision
from epsilon.understanding import ClipboardWatch, looks_secret

PRIMARY = {"left": 0, "top": 0, "width": 1920, "height": 1080}
LEFT = {"left": -1920, "top": 200, "width": 1920, "height": 1080}   # secondary monitor left of and lower than primary
SMALL = {"left": 1920, "top": 0, "width": 640, "height": 480}


class CursorCropTests(unittest.TestCase):
    def test_centred_on_the_pointer_at_full_size(self):
        self.assertEqual(vision.cursor_region((960, 540), [PRIMARY]),
                         {"left": 560, "top": 240, "width": 800, "height": 600})

    def test_slides_inside_the_monitor_at_edges(self):
        self.assertEqual(vision.cursor_region((5, 5), [PRIMARY]), {"left": 0, "top": 0, "width": 800, "height": 600})
        self.assertEqual(vision.cursor_region((1915, 1075), [PRIMARY]),
                         {"left": 1120, "top": 480, "width": 800, "height": 600})

    def test_negative_coordinates_on_a_secondary_monitor(self):
        region = vision.cursor_region((-1900, 250), [PRIMARY, LEFT])
        self.assertEqual(region, {"left": -1920, "top": 200, "width": 800, "height": 600})
        region = vision.cursor_region((-5, 1270), [PRIMARY, LEFT])
        self.assertEqual(region, {"left": -800, "top": 680, "width": 800, "height": 600}, "never spans monitors")

    def test_small_monitor_and_pointer_outside_every_monitor(self):
        self.assertEqual(vision.cursor_region((2000, 100), [PRIMARY, SMALL]), SMALL)
        nearest = vision.cursor_region((960, 1500), [PRIMARY, LEFT])  # below the primary: use the nearest
        self.assertEqual((nearest["left"], nearest["top"] + nearest["height"]), (560, 1080))

    def test_capture_mode_from_the_wording(self):
        cases = {"what is this": "cursor_crop", "what's this right here?": "cursor_crop",
                 "read this error": "cursor_crop", "what is under my mouse": "cursor_crop",
                 "what am I pointing at": "cursor_crop", "look right here": "cursor_crop",
                 "what is this song": "full", "read this email to me": "full", "what's on my screen": "full",
                 "look at this window": "active_window", "what is this on my screen": "full"}
        for said, mode in cases.items():
            self.assertEqual(vision.capture_mode(said), mode, said)

    def test_pointer_note_tells_the_model_where_this_is(self):
        messages = vision.question_messages("what is this", "img", pointer=True)
        self.assertIn("centre of this image", messages[1]["content"])
        self.assertNotIn("centre", vision.question_messages("what is this", "img")[1]["content"])

    def test_quick_pointing_phrases(self):
        from epsilon.brain import POINTING
        for said in ("what is this", "whats this icon", "read this error for me", "jarvis what am i pointing at",
                     "whats under my cursor", "look right here"):
            self.assertTrue(POINTING.fullmatch(said), said)
        for said in ("what is this song", "what is this about", "read this email", "whats this weather like"):
            self.assertFalse(POINTING.fullmatch(said), said)


class ClipboardTests(unittest.TestCase):
    def watch(self, text, changed_at=None, now=100.0):
        clock = Mock(return_value=now)
        sequence = Mock(return_value=1)
        watch = ClipboardWatch(sequence=sequence, read=lambda: text, clock=clock)
        watch.poll()
        if changed_at is not None:
            watch.changed_at = changed_at
        return watch

    def test_only_when_the_user_refers_to_it(self):
        self.assertIsNone(self.watch("hello").hint("explain this"))

    def test_recent_copy_is_shared_truncated(self):
        hint = self.watch("x = 1  # " + "a" * 400, changed_at=90.0).hint("explain what I just copied")
        self.assertEqual(hint["copied_seconds_ago"], 10)
        self.assertEqual(len(hint["text"]), 200)
        self.assertEqual(hint["chars"], 409)

    def test_old_copy_needs_the_word_clipboard(self):
        old = self.watch("some notes", changed_at=0.0, now=500.0)
        self.assertNotIn("text", old.hint("what did I copy earlier"))
        self.assertEqual(old.hint("read my clipboard")["text"], "some notes")

    def test_secrets_are_withheld(self):
        for secret in ("sk-ABCDEF1234567890abcdef", "password: hunter2", "Tr0ub4dor&3xK9", "ghp_" + "a" * 36,
                       "-----BEGIN RSA PRIVATE KEY-----"):
            self.assertTrue(looks_secret(secret), secret)
            hint = self.watch(secret, changed_at=99.0).hint("what's on my clipboard")
            self.assertNotIn("text", hint)
            self.assertIn("withheld", hint["note"])
        for ordinary in ("Hello world", "https://Example.com/Page1", r"C:\Users\Me\File1.txt", "def main():"):
            self.assertFalse(looks_secret(ordinary), ordinary)

    def test_change_detection(self):
        values = iter([1, 1, 2])
        watch = ClipboardWatch(sequence=lambda: next(values), read=lambda: "", clock=Mock(side_effect=[5.0, 9.0]))
        watch.poll()
        watch.poll()
        self.assertIsNone(watch.changed_at)
        watch.poll()
        self.assertEqual(watch.changed_at, 5.0)

    def test_snapshot_includes_hint_only_when_enabled(self):
        from epsilon import understanding
        brain = Mock(history=[{"role": "user", "content": "explain what I copied"}], agent=None)
        brain.config.clipboard_context = False
        with patch.object(understanding, "CLIPBOARD") as clipboard, \
                patch("epsilon.desktop._get_target_app_window", return_value=None), \
                patch("epsilon.desktop.now_playing", return_value=None):
            clipboard.hint.return_value = {"chars": 3, "text": "abc"}
            self.assertNotIn("clipboard", understanding.snapshot(brain))
            brain.config.clipboard_context = True
            self.assertEqual(understanding.snapshot(brain)["clipboard"]["text"], "abc")
            clipboard.hint.assert_called_with("explain what I copied")


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def test_vscode_titles(self):
        self.assertEqual(dev_tools.parse_vscode_title("● worker.py - Epsilon - Visual Studio Code"),
                         ("worker.py", "Epsilon", True))
        self.assertEqual(dev_tools.parse_vscode_title("Epsilon - Visual Studio Code"), ("", "Epsilon", False))
        self.assertEqual(dev_tools.parse_vscode_title("app.ts - shop [WSL: Ubuntu] - Visual Studio Code - Insiders"),
                         ("app.ts", "shop", False))
        self.assertEqual(dev_tools.parse_vscode_title("main.rs - game (Workspace) - Visual Studio Code"),
                         ("main.rs", "game", False))
        self.assertIsNone(dev_tools.parse_vscode_title("Inbox - Gmail - Google Chrome"))

    def test_folders_from_vscode_storage(self):
        project = self.root / "my project"
        project.mkdir()
        storage = self.root / "Code" / "User" / "globalStorage"
        storage.mkdir(parents=True)
        uri = project.resolve().as_uri()
        (storage / "storage.json").write_text(json.dumps({
            "windowsState": {"lastActiveWindow": {"folder": uri}, "openedWindows": []},
            "backupWorkspaces": {"folders": [{"folderUri": uri}, {"folderUri": "vscode-remote://wsl/x"}]}}),
            encoding="utf-8")
        self.assertEqual(dev_tools.known_folders(self.root), [project.resolve()])

    def test_resolution_order(self):
        shop, other = self.root / "shop", self.root / "other"
        shop.mkdir()
        other.mkdir()
        folders = [shop, other]
        title = "cart.py - shop - Visual Studio Code"
        self.assertEqual(dev_tools.resolve_workspace("", title, "", folders), (shop, "cart.py"))
        self.assertEqual(dev_tools.resolve_workspace("other", title, "", folders), (other, ""))
        self.assertEqual(dev_tools.resolve_workspace("", "Notepad", str(other), folders), (other, ""))
        self.assertEqual(dev_tools.resolve_workspace("", "Notepad", "", folders), (None, ""))
        self.assertEqual(dev_tools.resolve_workspace("missing", title, "", folders), (None, ""))


class GitTests(unittest.TestCase):
    def test_only_read_only_git_commands(self):
        for command in ("push", "reset", "checkout", "commit", "clean", "stash", "rebase", "merge", "add"):
            with self.assertRaises(PermissionError):
                dev_tools.git(".", command)

    def test_status_summary(self):
        text, data = dev_tools.summarize_status(
            "## main...origin/main [ahead 2, behind 1]\n M epsilon/worker.py\nA  new.py\n D old.py\n?? notes.md\n"
            "R  a.py -> b.py\nUU merge.py\n")
        self.assertEqual(text, "On branch main, 2 commits ahead, 1 behind: 1 modified, 1 added, 1 deleted, 1 renamed, "
                               "1 untracked, 1 conflicted. Including merge.py, worker.py, new.py, old.py, b.py, notes.md.")
        self.assertEqual(data["modified"], ["epsilon/worker.py"])
        self.assertEqual(dev_tools.summarize_status("## main\n")[0], "On branch main. The working tree is clean.")

    def test_diff_summary(self):
        text, data = dev_tools.summarize_diff("10\t2\tepsilon/worker.py\n-\t-\tlogo.png\n3\t30\tREADME.md\n", untracked=2)
        self.assertEqual(text, "3 files changed, 13 lines added and 32 removed. Most changed: README.md (+3, -30), "
                               "worker.py (+10, -2), logo.png (+0, -0). Plus 2 untracked files.")
        self.assertEqual(len(data["files"]), 3)
        self.assertEqual(dev_tools.summarize_diff("", 0)[0], "No changes to tracked files since the last commit.")

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_real_repository_through_the_environment(self):
        from epsilon.actions import WindowsEnvironment
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "demo"
            root.mkdir()
            run = lambda *a: subprocess.run(["git", "-C", str(root), *a], capture_output=True, check=True)
            run("init", "-q", "-b", "main")
            run("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "start")
            (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
            brain = Mock()
            brain.config.dev_workspace = str(root)
            env = WindowsEnvironment(brain)
            with patch("epsilon.dev_tools.find_vscode_title", return_value=""), \
                    patch("epsilon.dev_tools.known_folders", return_value=[]):
                status = env.git_status()
                self.assertTrue(status.ok)
                self.assertEqual(status.message, "demo: On branch main: 1 untracked. Including app.py.")
                diff = env.git_diff_summary()
                self.assertIn("1 new untracked file", diff.message)
                self.assertIn("The last commit was: start", diff.message)
                brain.config.dev_workspace = folder  # not a repository
                self.assertEqual(env.git_status().message, "That project isn't a Git repository.")
                brain.config.dev_workspace = ""
                self.assertIn("couldn't tell which project", env.git_status().message)

    def test_unexpected_git_errors_stay_in_the_log(self):
        from epsilon.actions import WindowsEnvironment
        result = WindowsEnvironment._git_failure(RuntimeError("fatal: bad object HEAD at C:/secret/path"))
        self.assertNotIn("secret", result.message)
        self.assertIn("secret", result.diagnostic)


class TestRunnerTests(unittest.TestCase):
    def project(self, folder, body):
        root = Path(folder)
        (root / "tests").mkdir()
        (root / "tests" / "test_demo.py").write_text(body, encoding="utf-8")
        return root

    def test_detection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(dev_tools.test_command(root), (None, ""))
            (root / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
            self.assertEqual(dev_tools.test_command(root)[1], "npm")
            (root / "tests").mkdir()
            (root / "tests" / "test_a.py").write_text("", encoding="utf-8")
            self.assertEqual(dev_tools.test_command(root)[1], "unittest")
            (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
            self.assertEqual(dev_tools.test_command(root)[1], "pytest")

    def test_summaries(self):
        ok = dev_tools.summarize_tests("unittest", "....\nRan 4 tests in 0.1s\n\nOK\n", 0, 0.1)
        self.assertEqual(ok[0], "All 4 tests passed.")
        bad = dev_tools.summarize_tests("unittest", "FAIL: test_one (t.T)\nERROR: test_two (t.T)\nRan 9 tests in 3s\n"
                                        "FAILED (failures=1, errors=1)\n", 1, 3.2)
        self.assertEqual(bad[0], "2 of 9 tests failed in 3 seconds: test_one, test_two.")
        pytest = dev_tools.summarize_tests("pytest", "FAILED tests/test_x.py::test_cart - assert 1 == 2\n"
                                           "1 failed, 41 passed in 2.31s\n", 1, 2.5)
        self.assertEqual(pytest[0], "1 test failed and 41 passed in 2 seconds: test_cart.")
        self.assertEqual(dev_tools.summarize_tests("npm", "Traceback ...", 1, 1)[0],
                         "The npm tests failed. The details are in the log.")

    def test_runs_a_real_suite(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.project(folder, "import unittest\nclass T(unittest.TestCase):\n"
                                        "    def test_a(self): pass\n    def test_b(self): self.fail('no')\n")
            with patch("epsilon.dev_tools.shutil.which", lambda name: sys.executable if name == "python" else None):
                ok, text, data = dev_tools.run_tests(root)
        self.assertFalse(ok)
        self.assertEqual(text, "1 of 2 tests failed: test_b.")
        self.assertEqual(data["runner"], "unittest")

    def test_cancelling_the_turn_kills_the_run(self):
        with tempfile.TemporaryDirectory() as folder:
            root = self.project(folder, "import time, unittest\nclass T(unittest.TestCase):\n"
                                        "    def test_slow(self): time.sleep(30)\n")
            started = time.monotonic()
            calls = iter([False, False, True])
            with patch("epsilon.dev_tools.shutil.which", lambda name: sys.executable if name == "python" else None), \
                    self.assertRaises(InterruptedError):
                dev_tools.run_tests(root, lambda: next(calls, True))
            self.assertLess(time.monotonic() - started, 10)

    def test_excerpt_is_numbered_and_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "big.py"
            path.write_text("\n".join(f"line {i}" for i in range(1, 201)), encoding="utf-8")
            text, first, last = dev_tools.excerpt(path, max_lines=10)
            self.assertEqual((first, last), (1, 10))
            self.assertTrue(text.startswith("1: line 1\n2: line 2"))
            self.assertEqual(dev_tools.find_file(Path(folder), "big.py"), path)
            self.assertIsNone(dev_tools.find_file(Path(folder), "missing.py"))


class DevDomainTests(unittest.TestCase):
    def test_dev_tools_are_registered_and_tests_only_on_request(self):
        from epsilon.actions import WindowsEnvironment
        from epsilon.agent import DOMAINS, REQUESTED_ONLY
        found = WindowsEnvironment(Mock()).tools(["dev"], Mock(state={}))
        self.assertEqual(set(found), set(DOMAINS["dev"]))
        self.assertTrue(REQUESTED_ONLY["run_project_tests"].search("run the unit tests"))
        self.assertFalse(REQUESTED_ONLY["run_project_tests"].search("what changed in my project"))


if __name__ == "__main__":
    unittest.main()
