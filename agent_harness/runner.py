"""Start and stop the detached headless `run --watch` manager.

The watch runner holds the runtime lock for as long as it lives, so `start`
refuses to launch a second one, and `stop` only ever signals a process whose
command line still identifies it as this home's watch runner.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .sandbox import runner_env

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
PID_FILE = "runner.pid"
WATCH_LOG = "watch.log"


def runner_command(home):
    return [sys.executable, "-m", "agent_harness", "--home", str(home), "run", "--watch"]


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_pid(store):
    try:
        return int(json.loads((store.root / PID_FILE).read_text())["pid"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def exited(pid):
    try:
        if os.waitpid(pid, os.WNOHANG)[0]:  # in tests the runner is our child
            return True
    except ChildProcessError:
        pass
    return not alive(pid)


def start_runner(home, store, command=None, settle=1.0):
    try:
        with store.lock():
            pass
    except RuntimeError:
        pid = read_pid(store)
        return {"status": "already_running", "pid": pid if pid and alive(pid) else None}
    log_path = store.root / WATCH_LOG
    with log_path.open("a") as log:
        runner = subprocess.Popen(command or runner_command(home), cwd=PACKAGE_ROOT,
                                  env=runner_env(PACKAGE_ROOT),
                                  stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                  start_new_session=True)
    (store.root / PID_FILE).write_text(
        json.dumps({"pid": runner.pid, "started_at": time.time(), "home": str(home)}) + "\n")
    time.sleep(settle)
    exit_code = runner.poll()
    if exit_code is None:
        return {"status": "started", "pid": runner.pid, "log": str(log_path)}
    try:
        tail = log_path.read_text().splitlines()[-20:]
    except OSError:
        tail = []
    return {"status": "failed", "exit_code": exit_code, "log_tail": tail}


def stop_runner(home, store, timeout=30.0):
    pid_file = store.root / PID_FILE
    pid = read_pid(store)
    if pid is None or not alive(pid):
        pid_file.unlink(missing_ok=True)
        return {"status": "not_running"}
    try:
        line = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                              capture_output=True, text=True).stdout
    except OSError as exc:
        # Without the command line the pid cannot be proven ours; never signal it.
        return {"status": "not_running", "pid": pid, "reason": f"cannot inspect process: {exc}"}
    if "run --watch" not in line or str(home) not in line:
        pid_file.unlink(missing_ok=True)
        return {"status": "not_running"}
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if exited(pid):
            pid_file.unlink(missing_ok=True)
            return {"status": "stopped", "pid": pid}
        time.sleep(0.2)
    return {"status": "timeout", "pid": pid}
