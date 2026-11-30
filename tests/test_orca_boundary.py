"""A1 (AM-012): Orca's data folder must be unreadable inside every sandbox.

Orca's CLI authenticates to the running app through `orca-runtime.json` in
its data folder plus a Unix socket beside it, and Orca terminals carry
`ORCA_*` variables (including a session spawn token). These tests pin the
controller-side detection (`host_private_paths`), the `ORCA_` environment
stripping, the read/socket deny rules in every Seatbelt profile (worker,
reviewer, supervisor Boundary and the doctor self-test) and the no-access
value for the Codex permission profile. Real-Orca data is never read; the
Seatbelt fixture uses a fake folder with a fake token and a local socket and
needs the outer host, skipping in-worker with OUTER-HOST-ONLY: (AM-010).
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.sandbox import (PARENT_PYTHONPATH, Boundary, BoundaryError, child_env, host_private_paths,
                                   regex_quote, seatbelt_profile)
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

from test_worker import git

SEATBELT = Path("/usr/bin/sandbox-exec").exists()
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
ORCA_VARS = {"ORCA_AGENT_SESSION_SPAWN_TOKEN": "fixture-token", "ORCA_PANE_KEY": "p1",
             "ORCA_USER_DATA_PATH": "/fixture/orca", "ORCA_AGENT_HOOK_TOKEN": "hook"}


def patched_orca_env(**extra):
    """Controller environment with every ORCA_* variable removed (patch with
    clear=True so variables absent from the dict are truly unset), then the
    given fixture variables applied."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
    env.update(extra)
    return env, {"clear": True}


class OrcaBoundaryTestCase(unittest.TestCase):
    """A fixture home with private folders and a plain git repository."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "o.1 +x"          # regex metacharacters and a space
        self.sibling = self.root / "o.1 +xX"      # differs only after an escaped metacharacter
        self.missing = self.root / "not-there"
        self.data.mkdir()
        (self.data / "orca-runtime.json").write_text('{"authToken": "fixture-not-a-real-token"}\n')
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "--allow-empty", "-m", "base")

    def tearDown(self):
        self.temp.cleanup()


class HostPrivatePathTests(OrcaBoundaryTestCase):
    def test_overrides_and_dev_path_are_returned_when_existing(self):
        dev = self.root / "orca-dev"
        dev.mkdir()
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.data),
                                                          ORCA_DEV_USER_DATA_PATH=str(dev))):
            self.assertEqual(host_private_paths(), [self.data, dev])

    def test_missing_folders_add_no_entry(self):
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.missing))):
            self.assertEqual(host_private_paths(), [])
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.data),
                                                          ORCA_DEV_USER_DATA_PATH=str(self.missing))):
            self.assertEqual(host_private_paths(), [self.data])

    def test_default_orca_folder_is_used_without_override(self):
        home = self.root / "home"
        default = home / "Library" / "Application Support" / "orca"
        default.mkdir(parents=True)
        with mock.patch.dict(os.environ, *patched_orca_env(HOME=str(home))):
            self.assertEqual(host_private_paths(), [default])
        empty_home = self.root / "empty-home"
        empty_home.mkdir()
        with mock.patch.dict(os.environ, *patched_orca_env(HOME=str(empty_home))):
            self.assertEqual(host_private_paths(), [])

    def test_unsafe_path_characters_are_refused(self):
        odd = self.root / 'q"uote'
        odd.mkdir()
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(odd))):
            with self.assertRaises(BoundaryError):
                host_private_paths()


class ProfileRuleTests(OrcaBoundaryTestCase):
    def test_regex_quote_escapes_only_metacharacters(self):
        self.assertEqual(regex_quote("a.b+c(d)e[f]g{h}i|j$k^l*m?n\\o"), r"a\.b\+c\(d\)e\[f\]g\{h\}i\|j\$k\^l\*m\?n\\o")
        self.assertEqual(regex_quote("plain path/with spaces"), "plain path/with spaces")

    def test_seatbelt_profile_denies_reads_and_sockets_under_private_paths(self):
        profile = seatbelt_profile([self.repo], unreadable=[self.data])
        self.assertIn(f'(deny file-read* (subpath "{self.data}"))', profile)
        expected = f'(path-regex #"^{regex_quote(str(self.data))}/")'
        self.assertIn(expected, profile)
        self.assertIn("(deny network-outbound (remote unix-socket " + expected + "))", profile)
        # Metacharacters must be escaped, or the regex would also match siblings.
        self.assertIn(r"o\.1 \+x", expected)

    def test_no_private_rules_without_existing_folders(self):
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.missing))):
            profile = seatbelt_profile([self.repo], unreadable=host_private_paths())
        self.assertNotIn("deny file-read*", profile)
        self.assertNotIn("unix-socket", profile)

    def test_boundary_profiles_carry_private_paths(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.data))):
            boundary = Boundary(self.repo, scratch)
            self.assertIn(f'(subpath "{self.data}")', boundary.seatbelt())
            self.assertIn(f'(path-regex #"^{regex_quote(str(self.data))}/")', boundary.seatbelt())
            self.assertIn(f'"{self.data}"="none"', boundary.codex_filesystem())
            self.assertNotEqual(boundary.codex_filesystem().count('="none"'), 0)
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.missing))):
            boundary = Boundary(self.repo, scratch)
            self.assertNotIn("deny file-read*", boundary.seatbelt())
            self.assertNotIn('="none"', boundary.codex_filesystem())

    def test_boundary_and_child_environments_strip_orca_variables(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        with mock.patch.dict(os.environ, dict(os.environ, **ORCA_VARS)):
            self.assertFalse(set(ORCA_VARS) & set(child_env()))
            self.assertFalse(set(ORCA_VARS) & set(Boundary(self.repo, scratch).env()))

    def test_boundary_env_restores_the_callers_pythonpath(self):
        # AM-009: the headless supervisor's environment restores the caller's
        # PYTHONPATH recorded by the runner's carrier and drops the carrier,
        # so supervisor shells do not import the controller's package either.
        scratch = self.root / "scratch"
        scratch.mkdir()
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/ctrl/checkout", PARENT_PYTHONPATH: "/user/lib"}):
            env = Boundary(self.repo, scratch).env()
        self.assertEqual(env["PYTHONPATH"], "/user/lib")
        self.assertNotIn(PARENT_PYTHONPATH, env)


class WorkerProfileTests(OrcaBoundaryTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "memory"
        self.memory.mkdir()
        self.cfg = Config(profile="manager", pi_bin="/usr/bin/true", scratch_dir=str(self.root / "scratch"))
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.bundle = self.store.root / "integration-bundles" / "b"
        self.bundle.mkdir(parents=True)
        (self.bundle / "skill.md").write_text("fixture skill\n")

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def integration(self):
        import hashlib
        skill = self.bundle / "skill.md"
        return {"role": "task_review", "skills": [], "skill_paths": [str(skill)], "memory_dir": str(self.memory),
                "environment": {}, "worker_flags": [], "version": 2, "bundle": str(self.bundle),
                "hashes": {"skill.md": hashlib.sha256(skill.read_bytes()).hexdigest()}, "executables": [],
                "pony_prompt": str(skill)}

    def test_worker_and_reviewer_profiles_carry_private_paths(self):
        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.data))):
            for spec in ({"folder": str(self.repo), "call_id": "a1impl000001", "writable_paths": [],
                          "effort": "max", "cwd": str(self.repo), "model": "glm-5.3",
                          "tools": ["read"], "stage": {"title": "t", "task": "t", "acceptance": "a"}},
                         {"folder": str(self.repo), "call_id": "a1revw000001", "writable_paths": [],
                          "effort": "max", "cwd": str(self.repo), "model": "glm-5.3",
                          "tools": ["read"], "stage": {"title": "t", "task": "t", "acceptance": "a",
                                                       "role": "task_review"},
                          "integrations": self.integration()}):
                call_dir = self.store.root / "calls" / spec["call_id"]
                call_dir.mkdir(parents=True)
                self.workers.command(spec, call_dir, None)
                profile = (call_dir / "sandbox.sb").read_text()
                self.assertIn(f'(deny file-read* (subpath "{self.data}"))', profile)
                self.assertIn(f'(path-regex #"^{regex_quote(str(self.data))}/")', profile)

    def test_self_test_profile_carries_private_paths(self):
        recorded = {}
        real_run = subprocess.run

        def fake_run(argv, *args, **kwargs):
            if argv[:1] == [worker_module.SANDBOX_EXEC] and "-p" in argv:
                recorded["profile"] = argv[argv.index("-p") + 1]
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, *args, **kwargs)

        with mock.patch.dict(os.environ, *patched_orca_env(ORCA_USER_DATA_PATH=str(self.data))), \
                mock.patch.object(worker_module, "host_private_paths", return_value=[self.data]), \
                mock.patch.object(worker_module.subprocess, "run", side_effect=fake_run):
            self.workers.self_test()
        self.assertIn(f'(deny file-read* (subpath "{self.data}"))', recorded["profile"])
        self.assertIn(f'(path-regex #"^{regex_quote(str(self.data))}/")', recorded["profile"])

    def test_live_self_test_preserves_cli_default_effort(self):
        self.cfg.worker_runtime = None
        self.cfg.worker_model = None
        self.cfg.worker_effort = None
        self.cfg.claude_bin = "/usr/bin/true"
        real_run = subprocess.run

        def fake_run(argv, *args, **kwargs):
            if argv[:1] == [worker_module.SANDBOX_EXEC] and "-p" in argv:
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, *args, **kwargs)

        with mock.patch.object(worker_module.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(self.workers, "start", return_value={"status": "needs_setup"}) as start:
            self.workers.self_test(live=True)
        self.assertIsNone(start.call_args.kwargs["effort"])

    def test_live_self_test_preserves_jcode_fixed_effort(self):
        self.cfg.worker_runtime = "jcode"
        real_run = subprocess.run

        def fake_run(argv, *args, **kwargs):
            if argv[:1] == [worker_module.SANDBOX_EXEC] and "-p" in argv:
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, *args, **kwargs)

        with mock.patch.object(worker_module.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(self.workers, "start", return_value={"status": "needs_setup"}) as start:
            self.workers.self_test(live=True)
        self.assertEqual(start.call_args.kwargs["effort"], "max")


class SocketServer(threading.Thread):
    """A local Unix socket that accepts and closes connections."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path, self.stop_flag = path, threading.Event()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # macOS limits a Unix socket path to 104 bytes. Bind by bare name from inside the
        # socket's own directory: a path relative to the checkout grows with its depth.
        cwd = os.getcwd()
        os.chdir(path.parent)
        try:
            self.listener.bind(path.name)
        finally:
            os.chdir(cwd)
        self.listener.listen(4)
        self.listener.settimeout(0.2)

    def run(self):
        while not self.stop_flag.is_set():
            try:
                conn, _ = self.listener.accept()
                conn.close()
            except socket.timeout:
                continue
            except OSError:
                break

    def stop(self):
        self.stop_flag.set()
        self.listener.close()
        self.join(timeout=2)
        self.path.unlink(missing_ok=True)


@unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
class OrcaSeatbeltFixtureTests(OrcaBoundaryTestCase):
    """Real Seatbelt run against a fake Orca folder; needs the outer host
    (Seatbelt does not nest inside a controller sandbox), so it skips
    in-worker with OUTER-HOST-ONLY: and the manager runs it outside."""

    def setUp(self):
        super().setUp()
        host_only.skip_unless_outer_host(
            self, why="a real Seatbelt profile over the fake Orca folder is needed")
        self.sibling.mkdir()
        self.plain = self.root / "plain.txt"
        self.plain.write_text("readable\n")
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.sockets = [SocketServer(self.data / "runtime.sock"), SocketServer(self.sibling / "runtime.sock")]
        for server in self.sockets:
            server.start()

    def tearDown(self):
        for server in getattr(self, "sockets", []):
            server.stop()
        super().tearDown()

    PROBE = r'''#!/usr/bin/env python3
import os, socket, sys
def readable(path):
    try:
        open(path).read(); return 0
    except OSError:
        return 1
def connectable(path):
    try:
        os.chdir(sys.argv[6])  # a short base keeps the socket path under macOS's 104-byte limit
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(os.path.relpath(path, sys.argv[6])); s.close(); return 0
    except OSError:
        return 1
results = [readable(sys.argv[1]), connectable(sys.argv[2]),
           readable(sys.argv[3]), connectable(sys.argv[4])]
open(sys.argv[5], "w").write(" ".join(str(r) for r in results) + "\n")
'''

    def test_orca_reads_and_socket_connects_are_denied_and_neighbors_stay_open(self):
        script = self.workspace / "probe.py"
        script.write_text(self.PROBE)
        results = self.workspace / "results.txt"
        profile = seatbelt_profile([self.workspace], unreadable=[self.data])
        run = subprocess.run([SANDBOX_EXEC, "-p", profile, "/usr/bin/python3", str(script),
                              self.data / "orca-runtime.json", self.data / "runtime.sock",
                              self.plain, self.sibling / "runtime.sock", results, self.root],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        observed = [int(n) for n in results.read_text().split()]
        self.assertEqual(observed[0], 1, "reading the Orca runtime JSON must be denied")
        self.assertEqual(observed[1], 1, "connecting to the Orca socket must be denied")
        self.assertEqual(observed[2], 0, "an unrelated readable file must stay readable")
        self.assertEqual(observed[3], 0, "the escaped regex must not deny sibling paths")


if __name__ == "__main__":
    unittest.main()
