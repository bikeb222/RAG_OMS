"""Exercise watchdog decisions without binding a LAN port or signalling real processes."""
from contextlib import ExitStack
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == "win32" and importlib.util.find_spec("psutil"),
                     "requires Windows supervisor dependencies")
class SupervisorTests(unittest.TestCase):
    def setUp(self):
        from tools import windows_service
        self.service = windows_service
        self.stack = self.enterContext(ExitStack())
        self.paused = Path(self.stack.enter_context(tempfile.TemporaryDirectory())) / "paused"
        self.stack.enter_context(patch.object(self.service, "PAUSED", self.paused))
        self.emit = self.stub("emit")
        self.inspect = self.stub("inspect_port")
        self.terminate = self.stub("terminate")
        self.launch = self.stack.enter_context(patch.object(self.service.subprocess, "Popen"))

    def stub(self, name):
        return self.stack.enter_context(patch.object(self.service, name))

    def test_stop_persists_across_checks(self):
        proc = Mock(pid=5)
        self.inspect.side_effect = [("healthy", proc, [5]), ("down", None, [])]
        self.assertEqual(0, self.service.supervise("stop"))
        self.assertTrue(self.paused.exists())
        self.assertEqual(0, self.service.supervise("check"))
        self.terminate.assert_called_once_with(proc)
        self.launch.assert_not_called()

    def test_conflict_does_not_terminate_owner_or_launch(self):
        self.inspect.return_value = ("port_conflict", None, [11])
        for action in ("start", "check", "stop"):
            self.assertEqual(2, self.service.supervise(action))
            self.emit.assert_called_with("port_conflict", pids=[11], action=action)
        self.launch.assert_not_called()
        self.terminate.assert_not_called()

    def test_live_process_requires_no_launch(self):
        self.inspect.return_value = ("healthy", Mock(pid=7), [7])
        self.assertEqual(0, self.service.supervise("check"))
        self.launch.assert_not_called()
        self.terminate.assert_not_called()

    def test_session_watcher_rechecks_after_five_minutes_and_honors_pause(self):
        folder = self.paused.parent
        enabled = folder / "session-watchdog.enabled"
        enabled.touch()
        self.paused.touch()
        self.inspect.return_value = ("down", None, [])
        with patch.object(self.service, "HOME_DIR", folder), \
             patch.object(self.service.time, "sleep", side_effect=lambda delay: enabled.unlink()) as sleep:
            self.assertEqual(0, self.service.watch_session())
        sleep.assert_called_once_with(300)
        self.emit.assert_any_call("paused", action="check", previous_pids=[])
        self.launch.assert_not_called()

    def test_failed_health_restarts_only_managed_worker(self):
        old, new = Mock(pid=5), Mock(pid=9)
        self.inspect.side_effect = [("unhealthy", old, [5]), ("healthy", new, [9])]
        self.assertEqual(0, self.service.supervise("check"))
        self.terminate.assert_called_once_with(old)
        self.launch.assert_called_once()
        self.emit.assert_called_with("started", pid=9)
