"""A3 (AM-011): the target repository's own harness runtimes stay read-only.

`WorkerCalls.runtimes()` protected the controller's store and the runtimes of
the checkout *running* the harness (`PACKAGE_ROOT/*/.runtime`). When one
harness checkout manages work on another (harness-released on harness-dev),
the target's own `manager/.runtime` was writable inside the worker's folder:
on 2026-10-28 a worker ran `graph prune` there (AM-011).

These tests pin that `runtimes()` additionally covers the target repository —
an existing `<repo>/.runtime` and every existing `<repo>/*/.runtime` (the
layout a harness profile `manager/config.json` beside `manager/.runtime`
uses) — deduplicated with the controller's own protections, with missing
directories, plain files and unrelated paths excluded, and never following a
`.runtime` symlink out of the repository. The repository root, not the call's
cwd, reaches every caller: worker and reviewer profiles
(`WorkerCalls.command`) and the headless supervisor boundary
(`Engine.boundary`), so the same target runtime set is protected everywhere.
The call's own scratch stays writable through the existing `reopened` rule.

The real-Seatbelt fixture (needs the outer host, like every Seatbelt test)
manages a separate fixture repo with `manager/config.json` and
`manager/.runtime/state.sqlite3` and proves the state file is denied while
ordinary repository files stay writable. No real runtime is ever touched.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# The sibling test modules (the git helper) are plain top-level modules,
# importable however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.engine import Engine
from agent_harness.folder import Folder
from agent_harness.sandbox import Boundary
from agent_harness.store import Store
from agent_harness.worker import PACKAGE_ROOT, WorkerCalls

from test_worker import git

SEATBELT = Path("/usr/bin/sandbox-exec").exists()
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
STATE = b"fixture runtime state\n"


def make_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "README.md").write_text("project\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    return path


def harness_profile(repo):
    """A target repository's harness profile: config.json beside .runtime,
    as `manager/run.py --home <repo>/manager` lays it out."""
    manager = repo / "manager"
    manager.mkdir(parents=True, exist_ok=True)
    Config(profile="manager", pi_bin="/usr/bin/true").save(manager / "config.json")
    runtime = manager / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "state.sqlite3").write_bytes(STATE)
    return runtime


class RuntimeTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "controller"
        self.home.mkdir()
        self.store = Store(self.home / ".runtime")
        self.cfg = Config(profile="manager", pi_bin="/usr/bin/true",
                          scratch_dir=str(self.root / "scratch"))
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.repo = make_repo(self.root / "target")

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def target_runtime_profile(self):
        """A managed target repo: a harness profile beside its runtime, plus a
        second runtime at the repository root and an unrelated directory."""
        manager_runtime = harness_profile(self.repo)
        root_runtime = self.repo / ".runtime"
        root_runtime.mkdir()
        (root_runtime / "graphs").mkdir()
        unrelated = self.repo / "unrelated"
        unrelated.mkdir()
        return manager_runtime, root_runtime, unrelated


class RuntimeDiscoveryTests(RuntimeTestCase):
    def test_runtimes_cover_controller_package_and_target_repositories(self):
        manager_runtime, root_runtime, unrelated = self.target_runtime_profile()
        found = self.workers.runtimes(Folder(self.repo).root)
        # The controller's own store stays protected...
        self.assertIn(self.store.root, found)
        # ...and so do the runtimes of every harness profile found in the
        # target repository: the profile beside manager/config.json and the
        # repository root's own .runtime.
        self.assertIn(manager_runtime.resolve(), found)
        self.assertIn(root_runtime.resolve(), found)
        # Unrelated directories and the package runtimes of the checkout
        # running the harness (whatever exists there) never drop out either.
        self.assertNotIn(unrelated.resolve(), found)
        package = {path.resolve() for path in PACKAGE_ROOT.glob("*/.runtime")}
        self.assertTrue(package <= set(found))

    def test_missing_directories_and_plain_files_are_not_protected(self):
        # A profile without a runtime, a plain file named .runtime and an
        # empty directory add nothing; the controller's protection stays.
        manager = self.repo / "manager"
        manager.mkdir()
        Config(profile="manager", pi_bin="/usr/bin/true").save(manager / "config.json")
        plain = self.repo / "plain"
        plain.mkdir()
        (plain / ".runtime").write_text("a file, not a directory\n")
        (self.repo / "empty").mkdir()
        found = self.workers.runtimes(Folder(self.repo).root)
        self.assertEqual(self.workers.runtimes(), found)

    def test_controller_runtime_inside_the_target_is_deduplicated(self):
        # One harness checkout working on itself: the controller's store is
        # also a <repo>/*/.runtime directory and must appear exactly once.
        self.store.db.close()
        self.store = Store(self.repo / "profile" / ".runtime")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        (self.repo / "profile" / "config.json").write_text("{}\n")
        found = self.workers.runtimes(Folder(self.repo).root)
        self.assertEqual(found.count(self.store.root), 1)

    def test_a_runtime_symlinked_outside_the_repository_is_ignored(self):
        # Untrusted repository content must not aim the write denial at an
        # unrelated external path: a symlinked .runtime that resolves outside
        # the repository root is not protected.
        external = self.root / "external"
        (external / ".runtime").mkdir(parents=True)
        (external / ".runtime" / "state.sqlite3").write_bytes(STATE)
        link = self.repo / "linked"
        link.symlink_to(external)
        found = self.workers.runtimes(Folder(self.repo).root)
        self.assertNotIn((external / ".runtime").resolve(), found)
        self.assertTrue(all(self.repo not in path.parents for path in found))


class SpyWorkers:
    """Records the folder every boundary construction passes to runtimes()."""

    def __init__(self, root):
        self.scratch_root = root / "scratch"
        self.protected = [root / "controller-runtime"]
        self.seen = "never called"

    def runtimes(self, folder=None):
        self.seen = folder
        return list(self.protected)


class TargetProfileTestCase(RuntimeTestCase):
    """Worker and reviewer profiles for a managed target repository."""

    def profile_for(self, **extra):
        # The call's cwd is a subdirectory: the protection must be discovered
        # from the repository root (the folder), not from where the call runs.
        sub = self.repo / "sub"
        sub.mkdir(exist_ok=True)
        spec = {"folder": str(self.repo), "call_id": "a3call0000001", "writable_paths": [],
                "effort": "max", "cwd": str(sub), "model": "glm-5.3",
                "tools": ["read"], "stage": {"title": "t", "task": "t", "acceptance": "a"}}
        spec.update(extra)
        call_dir = self.store.root / "calls" / spec["call_id"]
        call_dir.mkdir(parents=True)
        self.workers.command(spec, call_dir, None)
        return (call_dir / "sandbox.sb").read_text()

    def review_integration(self):
        import hashlib
        bundle = self.store.root / "integration-bundles" / "a3"
        bundle.mkdir(parents=True, exist_ok=True)
        skill = bundle / "skill.md"
        skill.write_text("fixture skill\n")
        memory = self.root / "memory"
        memory.mkdir(exist_ok=True)
        return {"role": "task_review", "skills": [], "skill_paths": [str(skill)],
                "memory_dir": str(memory), "environment": {}, "worker_flags": [],
                "version": 2, "bundle": str(bundle),
                "hashes": {"skill.md": hashlib.sha256(skill.read_bytes()).hexdigest()},
                "executables": [], "pony_prompt": str(skill)}


class TargetProfileTests(TargetProfileTestCase):
    def test_worker_profile_denies_the_target_runtimes_from_the_repository_root(self):
        manager_runtime, root_runtime, _ = self.target_runtime_profile()
        profile = self.profile_for()
        denied = [line for line in profile.splitlines() if line.startswith("(deny file-write* (")][0]
        for runtime in (manager_runtime, root_runtime):
            rule = f'(subpath "{runtime.resolve()}")'
            self.assertIn(rule, denied, rule)
        # The denial sits after the repository root, so only the runtimes
        # inside it become read-only.
        self.assertGreater(profile.index(denied), profile.index(f'(subpath "{self.repo.resolve()}")'))
        self.assertIn("(allow file-write*", profile)  # ordinary writes stay allowed

    def test_reviewer_profile_denies_the_target_runtimes_too(self):
        manager_runtime, root_runtime, _ = self.target_runtime_profile()
        profile = self.profile_for(integrations=self.review_integration(), call_id="a3revw0000001",
                                   stage={"title": "t", "task": "t", "acceptance": "a",
                                          "role": "task_review"})
        self.assertNotIn(f'(subpath "{self.repo.resolve()}")', profile)
        denied = [line for line in profile.splitlines() if line.startswith("(deny file-write* (")][0]
        for runtime in (manager_runtime, root_runtime):
            self.assertIn(f'(subpath "{runtime.resolve()}")', denied)

    def test_the_calls_own_scratch_stays_writable_inside_a_protected_runtime(self):
        # The existing reopened rule must keep surviving: a call whose scratch
        # lives inside a protected runtime (a deliberately odd profile) can
        # still write its scratch, because the reopen comes after the denial.
        manager_runtime, _, _ = self.target_runtime_profile()
        scratch = manager_runtime / "call-scratch"
        scratch.mkdir()
        cfg = Config(profile="manager", pi_bin="/usr/bin/true", scratch_dir=str(scratch))
        cfg.save(self.home / "config.json")
        workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        sub = self.repo / "sub"
        sub.mkdir(exist_ok=True)
        spec = {"folder": str(sub), "call_id": "a3scrch000001", "writable_paths": [],
                "effort": "max", "cwd": str(sub), "model": "glm-5.3",
                "tools": ["read"], "stage": {"title": "t", "task": "t", "acceptance": "a"}}
        call_dir = self.store.root / "calls" / spec["call_id"]
        call_dir.mkdir(parents=True)
        workers.command(spec, call_dir, None)
        profile = (call_dir / "sandbox.sb").read_text()
        scratch_call = scratch / spec["call_id"]
        deny_line = [line for line in profile.splitlines()
                     if f'(subpath "{manager_runtime.resolve()}")' in line][0]
        reopen = [line for line in profile.splitlines()
                  if line.startswith("(allow file-write*") and f'(subpath "{scratch_call.resolve()}")' in line]
        self.assertTrue(reopen, "the scratch must be reopened after the denial")
        self.assertGreater(profile.index(reopen[-1]), profile.index(deny_line))


class EngineBoundaryTests(RuntimeTestCase):
    def job(self):
        sub = self.repo / "sub"
        sub.mkdir(exist_ok=True)
        return {"id": "a3job00000001", "folder": str(sub), "write_grants": []}

    def test_engine_boundary_passes_the_repository_root_to_runtimes(self):
        spy = SpyWorkers(self.root)
        engine = Engine(self.cfg, self.store, None, spy)
        engine.boundary(self.job())
        # The repository root, not the job's folder or an arbitrary cwd.
        self.assertEqual(spy.seen, Folder(self.repo).root)

    def test_engine_boundary_protects_the_target_runtimes(self):
        manager_runtime, root_runtime, _ = self.target_runtime_profile()
        engine = Engine(self.cfg, self.store, None, self.workers)
        boundary = engine.boundary(self.job())
        self.assertIsInstance(boundary, Boundary)
        self.assertIn(manager_runtime.resolve(), boundary.protected_dirs)
        self.assertIn(root_runtime.resolve(), boundary.protected_dirs)
        profile = boundary.seatbelt()
        denied = [line for line in profile.splitlines() if line.startswith("(deny file-write* (")][0]
        for runtime in (manager_runtime, root_runtime):
            self.assertIn(f'(subpath "{runtime.resolve()}")', denied)


@unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
class TargetRuntimeSeatbeltTests(TargetProfileTestCase):
    """Real Seatbelt over the actual worker profile for a managed fixture
    repository: writes to the target's `manager/.runtime/state.sqlite3` are
    denied while ordinary repository files and the call's scratch stay
    writable. Seatbelt does not nest inside a controller sandbox (AM-010), so
    this skips in-worker with OUTER-HOST-ONLY: and the manager runs it on the
    outer host."""

    def setUp(self):
        super().setUp()
        host_only.skip_unless_outer_host(
            self, why="a real Seatbelt profile over the worker profile is needed")

    WRITE_PROBE = r'''#!/usr/bin/env python3
import sys
results = []
for path in sys.argv[1:-1]:
    try:
        with open(path, "a") as handle:
            handle.write("x")
        results.append(0)
    except OSError:
        results.append(1)
with open(sys.argv[-1], "w") as out:
    out.write(" ".join(str(r) for r in results) + "\n")
'''

    def test_target_runtime_state_is_denied_and_repo_files_stay_writable(self):
        manager_runtime, root_runtime, _ = self.target_runtime_profile()
        # The profile reopens exactly the call's own scratch directory.
        scratch = self.workers.scratch("a3call0000001")
        scratch.mkdir(parents=True)
        script = scratch / "probe.py"
        script.write_text(self.WRITE_PROBE)
        results = scratch / "results.txt"
        denied = [manager_runtime / "state.sqlite3", manager_runtime / "planted.txt",
                  root_runtime / "graphs" / "g.json"]
        allowed = [self.repo / "README.md", self.repo / "manager" / "notes.txt",
                   scratch / "free.txt"]
        before = sorted((str(p.relative_to(self.repo)), p.read_bytes())
                        for p in (manager_runtime / "state.sqlite3",))
        profile = self.profile_for()
        run = subprocess.run([SANDBOX_EXEC, "-p", profile, "/usr/bin/python3",
                              str(script), *denied, *allowed, results],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        observed = dict(zip([str(p) for p in (*denied, *allowed)],
                            (int(n) for n in results.read_text().split())))
        for path in denied:
            self.assertEqual(observed[str(path)], 1, f"write must be denied: {path}")
        for path in allowed:
            self.assertEqual(observed[str(path)], 0, f"write must be allowed: {path}")
        # The real state file is byte-identical and nothing was planted.
        self.assertEqual(sorted((str(p.relative_to(self.repo)), p.read_bytes())
                                for p in (manager_runtime / "state.sqlite3",)), before)
        self.assertFalse((manager_runtime / "planted.txt").exists())
        self.assertFalse((root_runtime / "graphs" / "g.json").exists())
        self.assertEqual((self.repo / "README.md").read_text(), "project\nx")
        self.assertEqual((self.repo / "manager" / "notes.txt").read_text(), "x")
        self.assertEqual((scratch / "free.txt").read_text(), "x")


if __name__ == "__main__":
    unittest.main()
