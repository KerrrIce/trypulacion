import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness.runner import PACKAGE_ROOT, runner_command, start_runner, stop_runner
from agent_harness.store import Store

# Dummy runners are detached on purpose and outlive the Popen that started them.
warnings.filterwarnings("ignore", message=r"subprocess \d+ is still running", category=ResourceWarning)


def sleeper(home):
    """A dummy whose command line looks like the real watch runner's."""
    return [sys.executable, "-c", "import time; time.sleep(60)", "run --watch", str(home)]


class RunnerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.store = Store(self.home / ".runtime")
        self.pids = []

    def tearDown(self):
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                continue
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        self.tmp.cleanup()

    def track(self, result):
        self.pids.append(result["pid"])
        return result

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def test_runner_command_targets_the_package(self):
        self.assertEqual(runner_command(self.home),
                         [sys.executable, "-m", "agent_harness", "--home", str(self.home), "run", "--watch"])
        self.assertTrue((PACKAGE_ROOT / "agent_harness" / "__init__.py").exists())

    def test_start_writes_pid_file_and_process_is_alive(self):
        result = self.track(start_runner(self.home, self.store, command=sleeper(self.home), settle=0.5))
        self.assertEqual(result["status"], "started")
        self.assertTrue(self.alive(result["pid"]))
        record = json.loads((self.store.root / "runner.pid").read_text())
        self.assertEqual(record["pid"], result["pid"])
        self.assertEqual(record["home"], str(self.home))
        self.assertGreater(record["started_at"], 0)
        self.assertEqual(result["log"], str(self.store.root / "watch.log"))
        self.assertTrue(Path(result["log"]).exists())

    def test_start_refuses_while_runtime_lock_is_held(self):
        with self.store.lock():
            result = start_runner(self.home, self.store, command=sleeper(self.home), settle=0.1)
        self.assertEqual(result, {"status": "already_running", "pid": None})
        self.assertFalse((self.store.root / "runner.pid").exists())
        self.assertFalse((self.store.root / "watch.log").exists())

    def test_start_reports_a_process_that_dies_immediately(self):
        result = start_runner(self.home, self.store, command=[sys.executable, "-c", "print('boom')"],
                              settle=0.5)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("boom", "\n".join(result["log_tail"]))

    def test_started_runner_carries_the_callers_pythonpath(self):
        # AM-009: the watch runner launches with this checkout importable and
        # the caller's own PYTHONPATH in the carrier, so worker children it
        # starts can restore the original value instead of the controller's.
        dump = self.home / "child-env.json"
        command = [sys.executable, "-c",
                   "import json, os, sys, time; json.dump(dict(os.environ), open(sys.argv[1], 'w')); time.sleep(60)",
                   str(dump), "run --watch", str(self.home)]
        saved = os.environ.pop("PYTHONPATH", None)
        os.environ["PYTHONPATH"] = "/user/lib"
        try:
            result = self.track(start_runner(self.home, self.store, command=command, settle=0.5))
        finally:
            if saved is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = saved
        self.assertEqual(result["status"], "started")
        env = json.loads(dump.read_text())
        os.kill(result["pid"], signal.SIGTERM)  # stop_runner itself is covered above
        self.assertEqual(env["PYTHONPATH"], str(PACKAGE_ROOT))
        self.assertEqual(env["AGENT_MANAGER_PARENT_PYTHONPATH"], "/user/lib")

    def test_stop_terminates_the_started_process(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        result = self.track(start_runner(self.home, self.store, command=sleeper(self.home), settle=0.5))
        stopped = stop_runner(self.home, self.store, timeout=10)
        self.assertEqual(stopped, {"status": "stopped", "pid": result["pid"]})
        self.assertFalse((self.store.root / "runner.pid").exists())
        self.assertFalse(self.alive(result["pid"]))

    def test_stop_without_pid_file_reports_not_running(self):
        self.assertEqual(stop_runner(self.home, self.store), {"status": "not_running"})

    def test_stop_ignores_a_dead_pid(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        (self.store.root / "runner.pid").write_text(
            json.dumps({"pid": dead.pid, "started_at": 0, "home": str(self.home)}))
        self.assertEqual(stop_runner(self.home, self.store), {"status": "not_running"})
        self.assertFalse((self.store.root / "runner.pid").exists())

    def test_stop_never_kills_a_foreign_live_pid(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        (self.store.root / "runner.pid").write_text(
            json.dumps({"pid": os.getpid(), "started_at": 0, "home": str(self.home)}))
        self.assertEqual(stop_runner(self.home, self.store, timeout=5), {"status": "not_running"})
        self.assertFalse((self.store.root / "runner.pid").exists())
        self.assertTrue(self.alive(os.getpid()))

    def test_stop_reports_timeout_when_sigterm_is_ignored(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        command = [sys.executable, "-c",
                   "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
                   "run --watch", str(self.home)]
        result = self.track(start_runner(self.home, self.store, command=command, settle=0.5))
        stopped = stop_runner(self.home, self.store, timeout=0.6)
        self.assertEqual(stopped, {"status": "timeout", "pid": result["pid"]})
        self.assertTrue((self.store.root / "runner.pid").exists())
        self.assertTrue(self.alive(result["pid"]))


if __name__ == "__main__":
    unittest.main()
