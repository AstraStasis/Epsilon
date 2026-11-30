import multiprocessing as mp
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from epsilon.actions import WindowsEnvironment
from epsilon.agent import SemanticAgent
from epsilon.core import Settings, is_sleep, is_stop


class HandoffRegressions(TestCase):
    def test_voice_controls_and_standby_default(self):
        self.assertFalse(Settings.load().start_awake)
        for text in ("stop stop stop stop", "Okay, Jarvis, stop!", "stop, please"):
            self.assertTrue(is_stop(text))
        self.assertFalse(is_stop("stop the music"))
        self.assertTrue(is_sleep("Okay, stand by. Stand by."))
        self.assertFalse(is_sleep("don't go to sleep"))

    def test_cancel_bypasses_planner_and_unasked_lock_is_unavailable(self):
        with TemporaryDirectory() as tmp:
            env = Mock()
            env.observe.return_value = {}
            env.tools.return_value = {"lock_screen": Mock()}
            brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, history=[], emit=Mock())
            agent = SemanticAgent(brain, env, Path(tmp)/"state.json")
            with patch.object(agent, "interpret", return_value={"goal": "halt", "steps": [
                    {"instruction": "halt", "tool": "lock_screen"}]}) as interpret:
                agent.run("stop stop stop")
                interpret.assert_not_called()
                agent.run("enough talking")
                env.execute.assert_not_called()

    def test_nested_file_search_and_exclusive_copy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "dest"
            dest.mkdir()
            source = dest / "example.txt"
            source.write_text("original")
            env = WindowsEnvironment(SimpleNamespace(epoch=mp.Value("i", 1), turn=1))
            self.assertEqual(env.find_files("xamp", tmp).data["paths"], [str(source)])
            self.assertTrue(env.copy_file(str(source), tmp).verified)
            source.write_text("changed")
            with self.assertRaises(Exception):
                env.copy_file(str(source), tmp)
            self.assertEqual((root / source.name).read_text(), "original")

    def test_generated_python_is_saved_and_run_from_the_same_path(self):
        from epsilon.agent import Result
        with TemporaryDirectory() as tmp, patch("epsilon.actions.ROOT", Path(tmp)):
            brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, emit=Mock(), pending_confirmation=None)
            env = WindowsEnvironment(brain)
            agent = SemanticAgent(brain, env, Path(tmp)/"state.json")
            def compose(request: str):
                agent.state["artifact"] = "print('ok')"
                return Result(True, "Wrote fixture.", True)
            steps = [{"instruction":"compose code", "tool":"compose_document"}, {"instruction":"run it", "tool":"run_file"}]
            replies = [{"decision":"act","finish_after_action":True,"next_action":{"tool":n,"args":a}}
                       for n,a in [("compose_document", {"request":"hello"}), ("run_file", {"path":"pong.py"})]]
            with patch.object(env, "compose_document", compose), patch.object(env, "observe", return_value={}), \
                    patch.object(env, "begin"), patch.object(agent, "interpret", return_value={
                    "domains":["documents"],"steps":steps}), patch.object(agent, "_json", side_effect=replies):
                agent.run("write a Python game and run it")
            saved, launched = agent.last_results[-2:]
            self.assertTrue(saved["verified"] and launched["verified"])
            self.assertEqual(saved["data"]["path"], launched["args"]["path"])
            self.assertEqual(Path(saved["data"]["path"]).read_text(), "print('ok')")

    def test_browser_inspection_retries_and_preserves_cancellation(self):
        from epsilon.core import Cancelled
        env = WindowsEnvironment(SimpleNamespace(epoch=mp.Value("i", 1), turn=1))
        with patch.object(env, "_inspect_window", side_effect=OSError("COM provider unavailable")) as inspect:
            self.assertFalse(env.inspect_window().ok)
            self.assertEqual(inspect.call_count, 2)
        with patch.object(env, "_inspect_window", side_effect=Cancelled):
            with self.assertRaises(Cancelled):
                env.inspect_window()

    def test_failed_browser_inspection_dispatches_one_visual_click(self):
        from epsilon.agent import Result
        with TemporaryDirectory() as tmp:
            brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, emit=Mock(), pending_confirmation=None)
            env = WindowsEnvironment(brain)
            agent = SemanticAgent(brain, env, Path(tmp)/"state.json")
            calls = []
            def visual(description: str):
                calls.append(description)
                return Result(True, "Opened fixture.", True, {"url":"https://example.org"})
            with patch.object(env, "observe", return_value={}), patch.object(env, "begin"), \
                    patch.object(env, "inspect_window", return_value=Result(False, "COM provider error")), \
                    patch.object(env, "click_on_screen", visual), patch.object(agent, "interpret", return_value={
                        "domains":["interface"],"steps":[{"tool":"click_control","instruction":"Click the first search result"}]}):
                agent.run("Click one of those websites")
            self.assertEqual(calls, ["Click the first search result"])
            self.assertEqual(agent.last_results[-1]["data"]["url"], "https://example.org")

    def test_tab_request_never_calls_application_close(self):
        with TemporaryDirectory() as tmp:
            brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, emit=Mock(), pending_confirmation=None)
            env = Mock()
            env.observe.return_value = {}
            def close_app():
                raise AssertionError("wrong scope")
            def close_tab(title: str):
                from epsilon.agent import Result
                return Result(True, "Closed tab")
            env.tools.return_value = {"close_application": close_app, "browser_close_tab": close_tab}
            env.execute.side_effect = lambda name, fn, args: fn(**args)
            agent = SemanticAgent(brain, env, Path(tmp)/"state.json")
            with patch.object(agent, "interpret", return_value={"mode":"action", "steps":[
                    {"instruction":"Close Twitch", "tool":"close_application"}]}), patch.object(
                        agent, "_json", return_value={"decision":"act", "finish_after_action":True,
                        "next_action":{"tool":"browser_close_tab", "args":{"title":"Twitch"}}}):
                agent.run("close the Twitch tab")
            self.assertEqual(env.execute.call_args.args[0], "browser_close_tab")

    def test_current_browser_search_reuses_interpretation(self):
        from epsilon.agent import Result
        with TemporaryDirectory() as tmp:
            brain = SimpleNamespace(epoch=mp.Value("i", 1), turn=1, emit=Mock(), pending_confirmation=None)
            env = Mock()
            env.observe.return_value = {"foreground": {"app": "opera.exe"}}
            def new_tab(browser="current"):
                return Result(True, "Opened new tab", True)
            def search(query, browser="current"):
                return Result(True, "Searched " + query, True)
            env.tools.return_value = {"browser_new_tab": new_tab, "browser_search": search}
            env.execute.side_effect = lambda name, fn, args: fn(**args)
            env.selected_text.return_value = "solar flares"
            agent = SemanticAgent(brain, env, Path(tmp)/"state.json")
            steps = [{"tool": name, "instruction": name} for name in env.tools.return_value]
            with patch.object(agent, "interpret", return_value={"mode":"action", "topic":"solar flares",
                    "steps":steps}) as interpret, patch.object(agent, "_json") as extra_call:
                agent.run("Open a new tab in this browser and search this topic")
            self.assertEqual(interpret.call_args.args[1]["selected_text"], "solar flares")
            self.assertEqual([call.args[0] for call in env.execute.call_args_list], list(env.tools.return_value))
            self.assertEqual(env.execute.call_args.args[2], {"browser":"current", "query":"solar flares"})
            extra_call.assert_not_called()
