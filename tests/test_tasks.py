"""Phase 3: background tasks run beside the conversation, can be cancelled, and report when done."""
import multiprocessing as mp
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from epsilon.agent import Result
from epsilon.core import Cancelled, advance, check
from epsilon.tasks import DetachedBrain, TaskEpoch, TaskManager


class FakeBrain:
    """The parts of Brain a task relies on: a token stream that obeys the epoch it is bound to."""
    label = "fake"

    def __init__(self):
        self.epoch = mp.get_context("spawn").Value("i", 1)
        self.turn = 1
        self.emit = Mock()
        self.history = [{"role": "user", "content": "hi"}]
        self.config = Mock(model="m")

    def _tokens(self, messages, limit=None, **kwargs):
        for word in ("one", "two", "three"):
            check(self.epoch, self.turn)
            yield word

    def answer(self):
        return " ".join(self._tokens([]))

    def remember(self, value):
        self.note = value

    @staticmethod
    def helper(x):
        return x * 2


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


class DetachedBrainTests(unittest.TestCase):
    def test_methods_run_against_the_task_epoch(self):
        brain = FakeBrain()
        view = DetachedBrain(brain, TaskEpoch())
        advance(brain.epoch)  # the user starts a new turn: the conversation's epoch moves on
        self.assertEqual(view.answer(), "one two three", "the task keeps going")
        with self.assertRaises(Cancelled):
            brain.answer()  # the live brain's old turn is cancelled as usual
        view.epoch.cancel()
        with self.assertRaises(Cancelled):
            view.answer()

    def test_state_does_not_leak_and_nothing_is_spoken(self):
        brain = FakeBrain()
        view = DetachedBrain(brain, TaskEpoch())
        view.remember("draft")
        self.assertFalse(hasattr(brain, "note"))
        self.assertIsNone(view.tasks)
        self.assertIsNone(view.tts.enqueue_sentence("hello"))
        self.assertEqual(view.helper(4), 8)
        self.assertIs(view.config, brain.config)
        self.assertEqual(view.history, brain.history)

    def test_only_log_events_are_forwarded(self):
        brain = FakeBrain()
        view = DetachedBrain(brain, TaskEpoch())
        view.emit("state", 7, "thinking")
        view.emit("metric", 7, {"x": 1})
        brain.emit.assert_called_once_with("metric", 0, {"x": 1})

    def test_model_calls_wait_for_the_conversation(self):
        brain = FakeBrain()
        busy = threading.Event()
        busy.set()
        view = DetachedBrain(brain, TaskEpoch(), foreground_busy=busy.is_set)
        result = {}
        thread = threading.Thread(target=lambda: result.update(text=" ".join(view._tokens([]))))
        thread.start()
        time.sleep(0.3)
        self.assertEqual(result, {}, "waits while Epsilon is answering")
        busy.clear()
        thread.join(timeout=3)
        self.assertEqual(result["text"], "one two three")


class TaskManagerTests(unittest.TestCase):
    def setUp(self):
        self.brain = FakeBrain()
        self.announce = Mock()
        self.tasks = TaskManager(self.brain, self.announce, com=False)

    def test_conversation_continues_while_a_slow_task_runs(self):
        release = threading.Event()

        def slow(view):
            while not release.wait(0.02):
                check(view.epoch, view.turn)
            return Result(True, "The report is ready.", True, {"offer": "open the file C:/x.docx"})
        task = self.tasks.submit("the report", slow)
        self.assertTrue(wait_for(lambda: task.status == "running"))
        # Meanwhile the user asks something else: a new turn, a full answer from the live brain.
        self.brain.turn = advance(self.brain.epoch)
        self.assertEqual(self.brain.answer(), "one two three")
        self.assertEqual(task.status, "running")
        self.assertEqual(self.tasks.describe()[:30], "I'm working on the report, for")
        release.set()
        self.assertTrue(wait_for(lambda: self.announce.called))
        self.announce.assert_called_once_with("The report is ready.", "done", "open the file C:/x.docx")
        self.assertEqual(task.status, "done")
        self.assertEqual(self.tasks.describe(), "Nothing right now. I finished the report a moment ago.")

    def test_cancel_stops_the_task_silently(self):
        def endless(view):
            while True:
                check(view.epoch, view.turn)
                time.sleep(0.01)
        task = self.tasks.submit("the research on tides", endless)
        self.assertTrue(wait_for(lambda: task.status == "running"))
        self.assertEqual([t.id for t in self.tasks.cancel("tides")], [task.id])
        self.assertTrue(wait_for(lambda: task.status == "cancelled"))
        time.sleep(0.05)
        self.announce.assert_not_called()
        self.assertEqual(self.tasks.active(), [])

    def test_two_run_at_once_and_the_rest_wait(self):
        gate = threading.Event()
        jobs = [self.tasks.submit(f"job {n}", lambda view: gate.wait(5) and "ok") for n in range(3)]
        self.assertTrue(wait_for(lambda: sum(t.status == "running" for t in jobs) == 2))
        time.sleep(0.05)
        self.assertEqual(sum(t.status == "queued" for t in jobs), 1)
        self.assertIn("waiting to start", self.tasks.describe())
        self.tasks.cancel("all")
        gate.set()
        self.assertTrue(wait_for(lambda: all(t.status in ("cancelled", "done") for t in jobs)))

    def test_failures_are_announced_without_tracebacks(self):
        def broken(view):
            raise RuntimeError("Traceback: boom at C:/secret")
        task = self.tasks.submit("the search for taxes", broken)
        self.assertTrue(wait_for(lambda: self.announce.called))
        self.assertEqual(task.status, "failed")
        text = self.announce.call_args[0][0]
        self.assertNotIn("secret", text)
        self.assertTrue(text.startswith("I couldn't finish the search for taxes"))

    def test_shutdown_cancels_everything(self):
        task = self.tasks.submit("long", lambda view: [check(view.epoch, view.turn) or time.sleep(0.01) for _ in range(500)])
        self.assertTrue(wait_for(lambda: task.status == "running"))
        self.tasks.shutdown()
        self.assertTrue(wait_for(lambda: task.status == "cancelled"))


class BackgroundToolTests(unittest.TestCase):
    def environment(self, tasks):
        from epsilon.actions import WindowsEnvironment
        brain = FakeBrain()
        brain.tasks = tasks
        brain.pending_confirmation = None
        env = WindowsEnvironment(brain)
        env.agent = Mock(state={})
        return env

    def test_slow_tools_start_a_task_and_answer_at_once(self):
        tasks = Mock()
        tasks.submit.return_value = Mock(id=3)
        env = self.environment(tasks)
        result = env.execute("research_topic", env.research_topic, {"topic": "black holes"})
        self.assertEqual(result.message, "On it, sir. I'll let you know when it's ready.")
        label, job, _ = tasks.submit.call_args[0]
        self.assertEqual(label, "the research on black holes")
        # The job runs the same tool on an environment bound to the task's own view.
        from epsilon.actions import WindowsEnvironment
        with patch.object(WindowsEnvironment, "research_topic", autospec=True,
                          side_effect=lambda env, **a: Result(True, f"done {a['topic']}", True)) as tool:
            view = DetachedBrain(env.brain, TaskEpoch())
            self.assertEqual(job(view).message, "done black holes")
            self.assertIs(tool.call_args[0][0].brain, view)
        env.execute("run_project_tests", env.run_project_tests, {})
        self.assertEqual(tasks.submit.call_args[0][0], "the tests")
        self.assertEqual(tasks.submit.call_args[0][2], "The tests have finished. ")

    def test_without_a_task_manager_tools_run_inline(self):
        env = self.environment(None)
        with patch.object(type(env), "search_all_files", return_value=Result(True, "found", True)) as tool:
            self.assertEqual(env.execute("search_all_files", env.search_all_files, {"query": "x"}).message, "found")
            tool.assert_called_once()

    def test_search_all_files_finds_newest_match(self):
        env = self.environment(None)
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "Documents" / "old").mkdir(parents=True)
            (home / "AppData").mkdir()
            (home / "AppData" / "tax notes.txt").write_text("skip me", encoding="utf-8")
            first = home / "Documents" / "old" / "Tax Return 2024.pdf"
            first.write_text("a", encoding="utf-8")
            newer = home / "Documents" / "tax return 2025.pdf"
            newer.write_text("b", encoding="utf-8")
            import os
            os.utime(first, (1, 1))
            with patch("pathlib.Path.home", return_value=home), patch("psutil.disk_partitions", return_value=[]):
                result = env.search_all_files("tax return")
        self.assertEqual(result.message, "I found tax return 2025.pdf in Documents and 1 more. Shall I open it?")
        self.assertEqual(len(result.data["paths"]), 2)
        self.assertTrue(result.data["offer"].startswith("open the file "))

    def test_reports_are_word_files_that_never_overwrite(self):
        from docx import Document
        from epsilon.actions import write_report
        with tempfile.TemporaryDirectory() as folder:
            first = write_report("Plan: Q1?", "# Goals\n- ship it\nPlain paragraph.", ["a: b - https://x"], Path(folder))
            second = write_report("Plan: Q1?", "Other", folder=Path(folder))
            self.assertNotEqual(first, second)
            self.assertTrue(first.name.startswith("Plan Q1 "))
            texts = [p.text for p in Document(str(first)).paragraphs]
        self.assertEqual(texts, ["Plan: Q1?", "Goals", "ship it", "Plain paragraph.", "Sources", "a: b - https://x"])

    def test_voice_phrases(self):
        from epsilon.brain import CANCEL_TASK_RE, TASKS_RE
        for said in ("what are you working on", "hows the research going", "is the draft ready yet",
                     "any background tasks running"):
            self.assertTrue(TASKS_RE.fullmatch(said), said)
        for said, kind in (("cancel that task", "task"), ("stop the research on tides", "research"),
                           ("cancel all the background tasks", "all the background tasks"), ("stop the tests", "tests")):
            match = CANCEL_TASK_RE.fullmatch(said)
            self.assertTrue(match, said)
            self.assertEqual(match.group(1), kind)
        self.assertFalse(CANCEL_TASK_RE.fullmatch("stop the music"))


if __name__ == "__main__":
    unittest.main()
