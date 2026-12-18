"""Phase 2: briefings, the system watchdog, watchers and when Epsilon may speak unprompted. No devices."""
from datetime import datetime
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from epsilon import proactive
from epsilon.core import Settings


class BriefingTests(unittest.TestCase):
    NOW = datetime(2026, 12, 7, 8, 5)

    def test_morning_briefing_covers_weather_schedule_mail_and_reminders(self):
        text = proactive.compose_briefing(
            self.NOW, weather={"place": "Manila", "temp": 26.4, "high": 31, "low": 24, "rain_chance": 60,
                               "sky": "light rain"},
            events=[("Standup", datetime(2026, 12, 7, 9, 30)), ("Dentist", datetime(2026, 12, 7, 15, 0))],
            unread=3, reminders=["call the bank"])
        self.assertTrue(text.startswith("Good morning, sir. It's Monday the 7th, 8:05 AM."))
        self.assertIn("In Manila it's 26 degrees with light rain, heading for 31, and a 60 percent chance of rain.", text)
        self.assertIn("You have 2 events today, starting with Standup at 9:30 AM, and 3 unread emails.", text)
        self.assertIn("Reminder for today: call the bank.", text)

    def test_return_briefing_counts_only_what_is_left(self):
        later = datetime(2026, 12, 7, 14, 0)
        text = proactive.compose_briefing(
            later, reason="return", events=[("Standup", datetime(2026, 12, 7, 9, 30)),
                                            ("Dentist", datetime(2026, 12, 7, 15, 0))], unread=None)
        self.assertTrue(text.startswith("Welcome back, sir."))
        self.assertIn("You have one event left today, Dentist at 3:00 PM.", text)
        self.assertNotIn("Standup", text)

    def test_clear_calendar_and_missing_sources_are_reported_honestly(self):
        clear = proactive.compose_briefing(self.NOW, events=[], unread=1)
        self.assertIn("Your calendar is clear today, and you have 1 unread email.", clear)
        done = proactive.compose_briefing(datetime(2026, 12, 7, 20, 0), events=[("Standup", datetime(2026, 12, 7, 9))])
        self.assertIn("There's nothing else on your calendar today.", done)
        bare = proactive.compose_briefing(self.NOW)  # nothing connected: no invented weather or mail
        self.assertEqual(bare, "Good morning, sir. It's Monday the 7th, 8:05 AM.")

    def test_briefing_once_per_day_and_on_return(self):
        self.assertEqual(proactive.should_brief({}, self.NOW), "morning")
        self.assertIsNone(proactive.should_brief({"last_briefing": "2026-12-07"}, self.NOW))
        self.assertIsNone(proactive.should_brief({}, datetime(2026, 12, 7, 2, 0)), "not at 2 AM")
        self.assertEqual(proactive.should_brief({"last_briefing": "2026-12-07"}, self.NOW, "return"), "return")

    def test_gather_uses_only_local_sources_when_nothing_is_connected(self):
        with tempfile.TemporaryDirectory() as folder:
            reminders = Mock(path=Path(folder) / "reminders.json")
            reminders.path.write_text(json.dumps([
                {"text": "water the plants", "trigger_time": datetime(2026, 12, 7, 18).timestamp()},
                {"text": "next week", "trigger_time": datetime(2026, 12, 14, 9).timestamp()},
                {"text": "old", "trigger_time": 0, "done": True}]), encoding="utf-8")
            state = proactive.ProactiveState(Path(folder) / "state.json")
            with patch("epsilon.google_apps.connected", return_value=False):
                text = proactive.gather_briefing(Settings(), reminders, "morning", state, now=self.NOW)
        self.assertIn("Reminder for today: water the plants.", text)
        self.assertNotIn("next week", text)
        self.assertNotIn("calendar", text)


class WatchdogTests(unittest.TestCase):
    def test_alerts_once_per_problem_until_the_cooldown_passes(self):
        dog = proactive.Watchdog(Settings(watchdog_gpu_temp_c=85), announce=Mock(), cooldown=900)
        hot = {"gpu_temp": 91, "ram_percent": 50, "disks": [("C:", 120.0)], "battery": None}
        self.assertEqual(dog.check(hot, now=0), ["the graphics card is running hot, at 91 degrees"])
        self.assertEqual(dog.check(hot, now=300), [])
        self.assertEqual(len(dog.check(hot, now=901)), 1)

    def test_each_resource_threshold(self):
        dog = proactive.Watchdog(Settings(), announce=Mock())
        alerts = dog.check({"gpu_temp": 60, "ram_percent": 95, "disks": [("D:", 4.2), ("C:", 80.0)],
                            "battery": (9, False)}, now=0)
        self.assertEqual(alerts, ["memory is nearly full, at 95 percent", "drive D is down to 4 gigabytes free",
                                  "the battery is at 9 percent and not charging"])
        self.assertEqual(proactive.Watchdog(Settings(), Mock()).check({"battery": (9, True)}, now=0), [],
                         "a charging laptop is fine")

    def test_background_loop_announces_and_stops(self):
        spoken = []
        done = threading.Event()
        def announce(text, cue):
            spoken.append((cue, text))
            done.set()
        dog = proactive.Watchdog(Settings(), announce, interval=0.01,
                                 probe=lambda: {"ram_percent": 97, "gpu_temp": 90})
        with patch.object(dog.stopped, "wait", side_effect=[False, True]):
            dog._run()
        expected = ("The graphics card is running hot, at 90 degrees. "
                    "Also, memory is nearly full, at 97 percent.")
        self.assertEqual(spoken, [("alert", expected)])


class FakeProbes:
    def __init__(self):
        self.running = {"code.exe": {10, 11}}
        self.titles = {}
        self.mail = []

    def processes(self):
        return {k: set(v) for k, v in self.running.items()}

    def window_title(self, hwnd):
        return self.titles.get(hwnd)

    def emails(self, query, after):
        self.query = query
        return list(self.mail)


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.watchers = proactive.Watchers(Path(self.folder.name) / "watchers.json")
        self.probes = FakeProbes()

    def tearDown(self):
        self.folder.cleanup()

    def test_process_exit_fires_once_and_cleans_up(self):
        ok, text = proactive.watch_process("VS Code", "finishes", watchers=self.watchers, probes=self.probes)
        self.assertTrue(ok)
        self.assertEqual(text, "I'll let you know when VS Code finishes.")
        self.assertEqual(self.watchers.tick(self.probes), [])
        self.probes.running = {"code.exe": {11}}
        self.assertEqual(self.watchers.tick(self.probes), [], "one of its processes is still alive")
        self.probes.running = {}
        fired = self.watchers.tick(self.probes)
        self.assertEqual([t for _, t in fired], ["VS Code finishing: it has finished."])
        self.assertEqual(self.watchers.active(), [])

    def test_nothing_to_wait_for_when_the_app_is_not_running(self):
        ok, text = proactive.watch_process("blender", "exit", watchers=self.watchers, probes=self.probes)
        self.assertFalse(ok)
        self.assertIn("isn't running", text)
        self.assertEqual(self.watchers.active(), [])

    def test_app_start_reminder_counts_only_a_new_launch(self):
        self.probes.running = {"chrome.exe": {5}}
        _, text = proactive.watch_process("chrome", "open", "check the delivery status",
                                          watchers=self.watchers, probes=self.probes)
        self.assertEqual(text, "I'll remind you to check the delivery status when you open chrome.")
        self.assertEqual(self.watchers.tick(self.probes), [], "already-open windows don't count")
        self.probes.running = {}
        self.assertEqual(self.watchers.tick(self.probes), [])
        self.probes.running = {"chrome.exe": {5}}  # pid reused after closing: still a new launch
        fired = self.watchers.tick(self.probes)
        self.assertEqual(fired[0][1], "You opened chrome. You asked me to remind you: check the delivery status.")

    def test_window_title_change_and_close(self):
        self.probes.titles = {77: "Rendering 40%"}
        ok, _ = proactive.watch_process("blender", "title", watchers=self.watchers, probes=self.probes,
                                        find_window=lambda name: (77, "Rendering 40%"))
        self.assertTrue(ok)
        self.assertEqual(self.watchers.tick(self.probes), [])
        self.probes.titles = {77: "Render complete"}
        self.assertIn("It now says: Render complete.", self.watchers.tick(self.probes)[0][1])
        self.watchers.add("title_change", "x", hwnd=78, title="a", app="Notepad")
        self.assertEqual(self.watchers.tick(self.probes)[0][1], "The Notepad window has closed.")

    def test_email_watcher_polls_only_when_asked_and_ignores_seen_mail(self):
        self.watchers.add("email", "an email from Sam", sender="Sam", subject="", since=100, seen=["old"])
        self.probes.mail = [{"id": "old", "from": "Sam", "subject": "Earlier"}]
        self.assertEqual(self.watchers.tick(self.probes, check_email=True), [])
        self.assertEqual(self.probes.query, "from:(Sam)")
        self.probes.mail.append({"id": "new", "from": "Sam", "subject": "Contract"})
        self.assertEqual(self.watchers.tick(self.probes, check_email=False), [])
        self.assertEqual(self.watchers.tick(self.probes, check_email=True)[0][1], "New email from Sam: Contract.")

    def test_watchers_expire(self):
        self.watchers.add("process_exit", "old job", exe="x.exe", pids=[1], now=0)
        self.assertEqual(self.watchers.tick(self.probes, now=10**9), [])
        self.assertEqual(json.loads(self.watchers.path.read_text(encoding="utf-8")), [])

    def test_list_and_cancel(self):
        self.watchers.add("process_exit", "ffmpeg finishing", exe="ffmpeg.exe", pids=[1])
        self.watchers.add("email", "an email from Sam", sender="Sam")
        self.assertEqual(self.watchers.describe(), "I'm watching 2 things: 1, ffmpeg finishing; 2, an email from Sam.")
        self.assertEqual([i["id"] for i in self.watchers.cancel("ffmpeg")], [1])
        self.assertEqual(self.watchers.cancel("nonexistent thing"), [])
        self.assertEqual([i["id"] for i in self.watchers.cancel("last")], [2])
        self.assertEqual(self.watchers.describe(), "I'm not watching anything at the moment.")

    def test_names_resolve_to_processes(self):
        self.assertEqual(proactive.resolve_exe("Visual Studio Code"), "code.exe")
        self.assertEqual(proactive.resolve_exe("the ffmpeg process", {"ffmpeg.exe": {1}}), "ffmpeg.exe")
        self.assertEqual(proactive.resolve_exe("handbrake", {"handbrakecli.exe": {1}}), "handbrakecli.exe")

    def test_service_hands_fired_watchers_to_the_supervisor(self):
        self.watchers.add("process_exit", "render finishing", exe="blender.exe", pids=[3])
        fired = []
        service = proactive.WatcherService(fired.append, self.watchers, self.probes, interval=0)
        with patch.object(service.stopped, "wait", side_effect=[False, True]):
            service._run()
        self.assertEqual(fired, ["Render finishing: it has finished."])

    def test_email_watch_needs_google_and_a_target(self):
        self.assertFalse(proactive.watch_email(watchers=self.watchers)[0])
        with patch("epsilon.google_apps.connected", return_value=False):
            self.assertIn("isn't connected", proactive.watch_email("Sam", watchers=self.watchers)[1])


class PresenceTests(unittest.TestCase):
    def test_notices_return_only_after_a_long_absence(self):
        presence = proactive.Presence(away_after=7200)
        self.assertIsNone(presence.update(3000))
        self.assertIsNone(presence.update(5))
        self.assertIsNone(presence.update(7300))
        self.assertEqual(presence.update(2), "return")
        self.assertIsNone(presence.update(1), "once per absence")


class AnnouncementGateTests(unittest.TestCase):
    def gate(self, **changes):
        from epsilon.worker import can_announce
        values = {"speech": Mock(**{"busy.return_value": False}), "paused": threading.Event(),
                  "jobs": queue.Queue(), "commands": queue.Queue(), "confirmation": None, "last": 0.0, "now": 10.0}
        values.update(changes)
        return can_announce(values["speech"], values["paused"], values["jobs"], values["commands"],
                            values["confirmation"], values["last"], values["now"])

    def test_waits_for_a_quiet_moment(self):
        self.assertTrue(self.gate())
        self.assertFalse(self.gate(speech=Mock(**{"busy.return_value": True})), "never talks over itself")
        paused = threading.Event()
        paused.set()
        self.assertFalse(self.gate(paused=paused), "never talks over the user")
        jobs = queue.Queue()
        jobs.put(1)
        self.assertFalse(self.gate(jobs=jobs), "a request is waiting")
        self.assertFalse(self.gate(confirmation=(1, None, (), {})), "a 'confirm' must not be confused")
        self.assertFalse(self.gate(last=9.0), "the conversation just ended")


class SupervisorProactiveTests(unittest.TestCase):
    def runtime(self, **settings):
        from epsilon.runtime import Supervisor
        runtime = Supervisor(Settings(**settings))
        runtime._wake = Mock()
        return runtime

    def test_awake_announcement_goes_straight_to_the_worker(self):
        runtime = self.runtime()
        runtime.mode, runtime.commands = "awake", queue.Queue()
        runtime._deliver("announce", {"text": "Done."})
        self.assertEqual(runtime.commands.get_nowait(), ("announce", 0, {"text": "Done."}))
        runtime._wake.assert_not_called()

    def test_standby_watcher_wakes_and_queues(self):
        runtime = self.runtime()
        runtime._deliver("announce", {"text": "Render finished."})
        runtime._wake.assert_called_once()
        runtime.commands = queue.Queue()
        runtime._flush_pending()
        self.assertEqual(runtime.commands.get_nowait()[0], "announce")

    def test_return_briefing_waits_for_the_next_wake_unless_auto_wake(self):
        runtime = self.runtime()
        runtime._presence = Mock(**{"update.return_value": "return"}, away_for=9000)
        with patch("epsilon.proactive.user_idle_seconds", return_value=1):
            runtime._check_presence(100)
        runtime._wake.assert_not_called()
        self.assertEqual(runtime._pending[0][:2], ("briefing", {"reason": "return"}))
        eager = self.runtime(briefing_auto_wake=True)
        eager._presence = runtime._presence
        with patch("epsilon.proactive.user_idle_seconds", return_value=1):
            eager._check_presence(100)
        eager._wake.assert_called_once()

    def test_stale_pending_items_are_dropped(self):
        runtime = self.runtime()
        runtime._pending = [("briefing", {"reason": "return"}, -5000.0)]
        runtime.commands = queue.Queue()
        with patch("epsilon.runtime.time.monotonic", return_value=10.0):
            runtime._flush_pending()
        self.assertTrue(runtime.commands.empty())

    def test_hold_blocks_idle_standby_across_turns(self):
        runtime = self.runtime()
        runtime._event(("hold", 0, True))
        self.assertTrue(runtime.hold)
        runtime._event(("hold", 0, False))
        self.assertFalse(runtime.hold)


class WatcherToolTests(unittest.TestCase):
    def test_watchers_domain_tools_exist(self):
        from epsilon.actions import WindowsEnvironment
        from epsilon.agent import DOMAINS
        found = WindowsEnvironment(Mock()).tools(["watchers"], Mock(state={}))
        self.assertEqual(set(found), set(DOMAINS["watchers"]))

    def test_quick_phrases(self):
        from epsilon.brain import BRIEFING_RE, UNWATCH_RE, WATCHING_RE
        for said in ("what are you watching", "what are you keeping an eye on for me", "list watchers"):
            self.assertTrue(WATCHING_RE.fullmatch(said), said)
        for said in ("stop watching", "cancel the watcher", "stop watching vs code", "cancel all watchers"):
            self.assertTrue(UNWATCH_RE.fullmatch(said), said)
        for said in ("brief me", "give me my morning briefing", "whats my day looking like", "morning brief"):
            self.assertTrue(BRIEFING_RE.fullmatch(said), said)
        for said in ("what are you doing", "watch this video", "brief history of rome"):
            self.assertFalse(WATCHING_RE.fullmatch(said) or UNWATCH_RE.fullmatch(said) or BRIEFING_RE.fullmatch(said))


if __name__ == "__main__":
    unittest.main()
