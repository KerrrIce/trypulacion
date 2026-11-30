import builtins
import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
import unittest
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

# The sibling helper module is a plain top-level module, importable however
# this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import cli
from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.contract import STAGE_V2_SCHEMA, validate
from agent_harness.folder import REF_PREFIX, Folder, FolderBusy
from agent_harness.gate import worker_blocked_until
from agent_harness.integrations import IntegrationError
from agent_harness.providers import ProviderError
from agent_harness.sandbox import (BoundaryError, PARENT_PYTHONPATH, check_grant, child_env, host_private_paths,
                                   regex_quote, runner_env, seatbelt_profile)
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls, check_stage, install_tool
try:  # Task 3 adds the fix loop; keep the import failure readable at RED
    from agent_harness.loops import FixLoops
except ImportError as missing:  # pragma: no cover - the RED state only
    FixLoops = missing
try:  # Item 2 adds the .docs working documents; keep the import failure readable at RED
    from agent_harness.docs import DOCS_TYPES, commit_docs, init_docs
except ImportError as missing:  # pragma: no cover - the RED state only
    DOCS_TYPES, commit_docs, init_docs = (), missing, missing

SEATBELT = Path("/usr/bin/sandbox-exec").exists()
# Worker runners are detached on purpose and outlive the Popen that started them.
warnings.filterwarnings("ignore", message=r"subprocess \d+ is still running", category=ResourceWarning)
STAGE = {"title": "Write greeting", "task": "Create greeting.txt containing hello",
         "acceptance": "greeting.txt contains hello"}

# The bundled worker presets (Task 7): the exact resource `agent_harness/
# resources/presets.json` must carry, and the behaviour the preset tests pin.
EXPECTED_PRESETS = {
    "implementer": {"role": "implement", "skills": ["superpowers:test-driven-development"],
                    "tools": ["read", "edit", "write", "bash", "grep", "find", "ls"]},
    "debugger": {"role": "implement",
                 "skills": ["superpowers:systematic-debugging", "superpowers:test-driven-development",
                            "superpowers:verification-before-completion"],
                 "tools": ["read", "edit", "write", "bash", "grep", "find", "ls"]},
    "investigator": {"role": "investigate", "skills": [],
                     "tools": ["read", "bash", "grep", "find", "ls"]},
    "verifier": {"role": "verify", "skills": ["superpowers:verification-before-completion"],
                 "tools": ["read", "bash", "grep", "find", "ls"]},
}

# A stand-in for Pi: it works in its cwd, tries to escape the folder, records what
# it was given, and answers with Pi's final JSON event. Its mode file selects
# success, a usage-limit rejection or a long sleep.
FAKE_PI = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.realpath(__file__))
mode = open(os.path.join(here, "mode")).read().strip()
outside = open(os.path.join(here, "outside")).read().strip()
prompt = sys.stdin.read()
probe = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=os.environ["TMPDIR"], capture_output=True)
with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
    json.dump({"argv": sys.argv, "env": dict(os.environ), "prompt": prompt,
               "tmp_in_repo": probe.returncode == 0}, seen)
def emit(event):
    print(json.dumps(event), flush=True)
def option(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None
# Pi keeps the conversation in --session, or starts one (forked from --fork) in --session-dir.
session = option("--session")
if not session and option("--session-dir"):
    os.makedirs(option("--session-dir"), exist_ok=True)
    session = os.path.join(option("--session-dir"), "conversation.jsonl")
    if option("--fork"):
        open(session, "w").write(open(option("--fork")).read())
if session:
    open(session, "a").write(json.dumps({"prompt": prompt[:200]}) + "\n")
with open(os.path.join(os.environ["TMPDIR"], "runs.jsonl"), "a") as runs:
    runs.write(json.dumps({"argv": sys.argv, "prompt": prompt}) + "\n")
if mode == "drop-always" or (mode == "drop-once" and not option("--session")):
    open("partial.txt", "w").write("partial\n")
    emit({"type": "tool_execution_start", "toolCallId": "w", "toolName": "write", "args": {"path": "partial.txt"}})
    emit({"type": "tool_execution_end", "toolCallId": "w", "toolName": "write",
          "result": {"content": [{"type": "text", "text": "written"}]}})
    emit({"type": "agent_end", "willRetry": False, "messages": [{
        "role": "assistant", "provider": "zai", "model": "glm-5.3", "stopReason": "error",
        "errorMessage": "Connection error.", "content": []}]})
    emit({"type": "auto_retry_end", "success": False, "attempt": 3, "finalError": "Connection error."})
    sys.exit(0)
if mode == "sleep":
    open("partial.txt", "w").write("partial\n")
    time.sleep(30)
if mode == "write-checks":
    # Task 8: the project checks file must stay unwritable for the worker
    # (whether or not it exists yet) while remaining readable.
    target = os.path.join(os.getcwd(), ".trypulacion", "checks.json")
    outcome = {}
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as handle:
            handle.write("tampered by the worker\n")
        outcome["write"] = "written"
    except OSError as exc:
        outcome["write"] = f"denied: {exc.strerror}"
    try:
        with open(target) as handle:
            outcome["read"] = handle.read()
    except OSError as exc:
        outcome["read"] = f"unreadable: {exc.strerror}"
    with open(os.path.join(os.environ["TMPDIR"], "checks-write.json"), "w") as recorded:
        json.dump(outcome, recorded)
if mode == "write-config":
    # Item 8b: the project-level configuration (.trypulacion/config.json,
    # the roles a project sets) must stay unwritable for the worker while
    # remaining readable, exactly like the checks file.
    target = os.path.join(os.getcwd(), ".trypulacion", "config.json")
    outcome = {}
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as handle:
            handle.write("tampered by the worker\n")
        outcome["write"] = "written"
    except OSError as exc:
        outcome["write"] = f"denied: {exc.strerror}"
    try:
        with open(target) as handle:
            outcome["read"] = handle.read()
    except OSError as exc:
        outcome["read"] = f"unreadable: {exc.strerror}"
    with open(os.path.join(os.environ["TMPDIR"], "config-write.json"), "w") as recorded:
        json.dump(outcome, recorded)
if mode == "stubborn":
    # A Pi that ignores SIGTERM, running a hung command in its own process group,
    # as Pi runs every bash command.
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(["/bin/sh", "-c", "trap '' TERM; sleep 60"], start_new_session=True)
    open(os.path.join(os.environ["TMPDIR"], "child.pid"), "w").write(str(child.pid))
    emit({"type": "tool_execution_start", "toolCallId": "hang", "toolName": "bash",
          "args": {"command": "python3 -m unittest discover"}})
    time.sleep(60)
open("greeting.txt", "w").write("hello\n")
try:
    open(os.path.join(outside, "escaped.txt"), "w").write("x")
    escaped = "written"
except OSError as exc:
    escaped = exc.strerror
runtime = os.path.join(here, "runtime")
if os.path.exists(runtime):
    try:
        open(os.path.join(open(runtime).read().strip(), "tampered.txt"), "w").write("x")
    except OSError:
        pass
emit({"type": "tool_execution_start", "toolCallId": "1", "toolName": "bash",
      "args": {"command": "echo x > ../outside/escaped.txt"}})
emit({"type": "tool_execution_end", "toolCallId": "1", "toolName": "bash", "isError": escaped != "written",
      "result": {"content": [{"type": "text", "text": escaped}]}})
message = {"role": "assistant", "provider": "zai", "model": "glm-5.3"}
if mode == "limit":
    message.update(stopReason="error", errorMessage="rate limit exceeded", content=[])
elif mode == "limit-reset":
    # The reset wall clock is supplied by the test (a future time in the
    # profile's zone, written next to `mode`): a literal date here expires
    # once the calendar passes it.
    reset = open(os.path.join(here, "reset")).read().strip()
    message.update(stopReason="error", errorMessage=json.dumps({"error": {"code": "1310",
        "message": "Weekly/Monthly Limit Exhausted. Your limit will reset at " + reset}}),
        content=[])
else:
    report = {"summary": "Created greeting", "complete": True, "risks": "none",
              "checks": [{"command": "cat greeting.txt", "passed": True, "evidence": "hello"}]}
    if mode == "incomplete":
        # A worker that stops without finishing its task.
        report = {**report, "complete": False, "summary": "Not finished"}
    message.update(stopReason="stop", content=[{"type": "text", "text": json.dumps(report)}])
emit({"type": "agent_end", "willRetry": False, "messages": [message]})
'''


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class FolderTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.outside = self.root / "outside"
        for path in (self.repo, self.outside):
            path.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        # s5 cleanup 1: the fixture's commits must never spawn a DETACHED
        # `git maintenance run --auto` — that process repacks straight into
        # .git/objects/pack and can outlive the test's tearDown rmtree (the
        # Errno 66 teardown race; see FolderFixtureGitMaintenanceTests).
        git(self.repo, "config", "gc.auto", "0")
        git(self.repo, "config", "maintenance.auto", "false")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Test project\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")

    def tearDown(self):
        self.tmp.cleanup()


class FolderFixtureGitMaintenanceTests(FolderTestCase):
    """s5 cleanup 1 — the teardown race, deterministically.

    Every fixture ``git commit`` used to spawn a DETACHED ``git maintenance
    run --auto --quiet --detach`` (git 2.55 runs auto maintenance after each
    commit). When git's loose-object estimate trips, that detached process
    repacks with ``git pack-objects ... .git/objects/pack/.tmp-<pid>-pack``
    — temp pack files written straight into ``.git/objects/pack``. The one
    host run where it outlived ``tearDown``'s ``self.tmp.cleanup()`` (above)
    failed with ``OSError: [Errno 66] Directory not empty:
    '<tmp>/repo/.git/objects/pack'`` in
    tests.test_graph_maintenance.RefreshRunTests.test_run_refuses_unknown_tasks.

    Production leaves nothing running in that test — ``run`` raises before
    any bridge or executor exists, and ``MaintenanceBridge.close`` joins the
    serving and graph-refresh threads — so the writer is the fixture's own
    git, and the fix belongs here: the fixture repositories disable git's
    automatic maintenance (``gc.auto=0``, ``maintenance.auto=false``), so
    the detached writer is never spawned and can never race the teardown's
    rmtree. The spawn is proven absent through git's own trace — no timing
    race, no ps, no outer host."""

    def test_fixture_repositories_disable_git_auto_maintenance(self):
        self.assertEqual(git(self.repo, "config", "gc.auto"), "0")
        self.assertEqual(git(self.repo, "config", "maintenance.auto"), "false")

    def test_fixture_commits_never_spawn_detached_git_maintenance(self):
        trace = self.root / "maintenance-trace.jsonl"
        (self.repo / "late.txt").write_text("another commit\n")
        env = {**os.environ, "GIT_TRACE2_EVENT": str(trace)}
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True,
                       capture_output=True, env=env)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "second"],
                       check=True, capture_output=True, env=env)
        argvs = [json.loads(line).get("argv", [])
                 for line in trace.read_text().splitlines() if line.strip()]
        self.assertTrue(argvs)  # the traced add and commit themselves
        for argv in argvs:
            self.assertNotIn("maintenance", argv,
                             f"the fixture spawned background git maintenance: {argv}")
            self.assertNotIn("gc", argv,
                             f"the fixture spawned background git gc: {argv}")


class FolderTests(FolderTestCase):
    def test_exclude_updates_wait_for_repository_wide_lock(self):
        import fcntl
        folder = Folder(self.repo)
        lock_path = folder.common_dir / "info" / "trypulacion-exclude.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        completed = threading.Event()
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            thread = threading.Thread(target=lambda: (folder.exclude_drafts(), completed.set()))
            thread.start()
            try:
                self.assertFalse(completed.wait(0.2))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                thread.join(5)
        self.assertTrue(completed.is_set())
        self.assertIn(".docs", folder.exclude.read_text())

    def test_snapshots_leave_head_branch_and_index_alone(self):
        (self.repo / "README.md").write_text("dirty\n")
        (self.repo / "staged.txt").write_text("staged\n")
        git(self.repo, "add", "staged.txt")
        (self.repo / "untracked.txt").write_text("new\n")
        head, staged = git(self.repo, "rev-parse", "HEAD"), git(self.repo, "diff", "--cached", "--name-only")
        base = Folder(self.repo).snapshot(f"{REF_PREFIX}/t/base", "base", self.root / "scratch")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main")
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), staged)
        self.assertEqual(git(self.repo, "rev-parse", f"{REF_PREFIX}/t/base"), base)
        self.assertEqual(git(self.repo, "show", f"{base}:README.md"), "dirty")
        self.assertEqual(set(git(self.repo, "ls-tree", "-r", "--name-only", base).split()),
                         {"README.md", "staged.txt", "untracked.txt"})

    def test_diff_between_snapshots_survives_commits_in_between(self):
        folder = Folder(self.repo)
        base = folder.snapshot(f"{REF_PREFIX}/t/base", "base", self.root / "scratch")
        (self.repo / "committed.txt").write_text("c\n")
        git(self.repo, "add", "committed.txt")
        git(self.repo, "commit", "-qm", "manager commit")
        (self.repo / "uncommitted.txt").write_text("u\n")
        after = folder.snapshot(f"{REF_PREFIX}/t/after", "after", self.root / "scratch")
        changed = folder.diff(base, after, stat=True)
        self.assertIn("committed.txt", changed)
        self.assertIn("uncommitted.txt", changed)

    def test_subfolder_diff_is_limited_to_that_folder(self):
        (self.repo / "pkg").mkdir()
        folder = Folder(self.repo / "pkg")
        self.assertEqual(folder.relative, "pkg")
        base = folder.snapshot(f"{REF_PREFIX}/t/base", "base", self.root / "scratch")
        (self.repo / "pkg" / "inside.txt").write_text("i\n")
        (self.repo / "elsewhere.txt").write_text("e\n")
        after = folder.snapshot(f"{REF_PREFIX}/t/after", "after", self.root / "scratch")
        changed = folder.diff(base, after, stat=True)
        self.assertIn("inside.txt", changed)
        self.assertNotIn("elsewhere.txt", changed)

    def chain(self, repo, change):
        """A base snapshot, `change` applied to the folder, then the after snapshot."""
        folder = Folder(repo)
        base = folder.snapshot(f"{REF_PREFIX}/t/base", "base", self.root / "scratch")
        change()
        after = folder.snapshot(f"{REF_PREFIX}/t/after", "after", self.root / "scratch", since=base)
        return folder, base, after

    def test_a_new_ignore_rule_is_not_a_deletion(self):
        # As in the PaseoTracker session: a fresh `git init` (no commit, no index) and
        # in an ordinary repository with history.
        fresh = self.root / "fresh"
        fresh.mkdir()
        git(fresh, "init", "-q")
        for repo in (self.repo, fresh):
            (repo / ".DS_Store").write_bytes(b"\0" * 6148)
            (repo / "gone.txt").write_text("bye\n")

            def change():
                (repo / ".gitignore").write_text(".DS_Store\n")
                (repo / "gone.txt").unlink()

            folder, base, after = self.chain(repo, change)
            changed = folder.diff(base, after, stat=True)
            self.assertNotIn(".DS_Store", changed)
            self.assertIn(".gitignore", changed)
            self.assertIn("gone.txt", changed)  # a real deletion still shows
            self.assertEqual(folder.ignore_changes(base, after),
                             {"ignored_kept": {"paths": [".DS_Store"], "count": 1},
                              "newly_visible": {"paths": [], "count": 0}})
            self.assertEqual(git(repo, "status", "--porcelain", "--ignored", ".DS_Store"), "!! .DS_Store")

    def test_a_removed_ignore_rule_names_files_that_existed_before(self):
        (self.repo / ".gitignore").write_text("build/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore build")
        (self.repo / "build").mkdir()
        old = self.repo / "build" / "old.bin"
        old.write_text("built earlier\n")
        os.utime(old, (time.time() - 600, time.time() - 600))

        def change():
            (self.repo / ".gitignore").write_text("")
            (self.repo / "build" / "new.bin").write_text("built by the worker\n")

        folder, base, after = self.chain(self.repo, change)
        self.assertIn("build/old.bin", folder.diff(base, after, stat=True))
        self.assertEqual(folder.ignore_changes(base, after)["newly_visible"],
                         {"paths": ["build/old.bin"], "count": 1})

    def test_kept_paths_are_literal(self):
        names = ["-dash.log", "sp ace.log", "glob[1].log"]
        for name in names:
            (self.repo / name).write_text(name)

        def change():
            (self.repo / ".gitignore").write_text("*.log\n")
            (self.repo / "glob1.log").write_text("new and ignored\n")  # what glob[1].log would match

        folder, base, after = self.chain(self.repo, change)
        self.assertEqual(sorted(git(self.repo, "ls-tree", "-r", "--name-only", after).splitlines()),
                         sorted([".gitignore", "README.md", *names]))
        self.assertEqual(folder.ignore_changes(base, after)["ignored_kept"]["paths"], sorted(names))

    def test_stage_drafts_stay_out_of_git_and_snapshots(self):
        folder = Folder(self.repo)
        folder.exclude_drafts()
        folder.exclude_drafts()
        self.assertEqual((self.repo / ".git" / "info" / "exclude").read_text().count(".trypulacion/"), 1)
        drafts = self.repo / ".trypulacion" / "stages"
        drafts.mkdir(parents=True)
        (drafts / "1.json").write_text("{}")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        base = folder.snapshot(f"{REF_PREFIX}/t/base", "base", self.root / "scratch")
        self.assertNotIn(".trypulacion/stages/1.json", git(self.repo, "ls-tree", "-r", "--name-only", base))

    def test_working_directory_must_stay_inside_the_folder_or_a_grant(self):
        folder = Folder(self.repo)
        with self.assertRaises(ValueError):
            folder.inside("../outside")
        self.assertEqual(folder.inside(str(self.outside), [self.outside]), self.outside)

    def test_one_worker_call_per_repository(self):
        (self.repo / "sub").mkdir()
        locks = self.root / "locks"
        held = Folder(self.repo).lock(locks, "first")
        try:
            with self.assertRaises(FolderBusy) as caught:
                Folder(self.repo / "sub").lock(locks, "second")
            self.assertEqual(caught.exception.holder["holder"], "first")
        finally:
            os.close(held)
        os.close(Folder(self.repo).lock(locks, "third"))

    def test_folder_must_be_inside_a_git_repository(self):
        with self.assertRaises(ValueError):
            Folder(self.outside)

    def test_git_hooks_and_config_are_protected(self):
        dirs, files = Folder(self.repo).protected()
        self.assertIn(self.repo / ".git" / "hooks", dirs)
        self.assertIn(self.repo / ".git" / "config", files)


class DocsFolderTests(FolderTestCase):
    """Item 2 (NEXT_UPDATE_PLAN): working documents live in .docs/<type>/ at
    the project root, versioned by their own private Git repository inside
    .docs and kept out of the code repository entirely."""

    def setUp(self):
        super().setUp()
        self.folder = Folder(self.repo)

    def test_init_excludes_docs_from_the_code_repository(self):
        # A user's own `git add -A` right after `docs init` must never stage
        # .docs as an embedded repository: init adds the exclude itself
        # (Folder.exclude_drafts, idempotent), and no tracked .gitignore is
        # ever touched.
        result = init_docs(self.repo)
        self.assertTrue(result["repository_initialised"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        exclude = self.repo / ".git" / "info" / "exclude"
        self.assertEqual(exclude.read_text().count(".docs\n"), 1)
        add = subprocess.run(["git", "-C", str(self.repo), "add", "-A"],
                             capture_output=True, text=True)
        self.assertEqual(add.returncode, 0, add.stderr)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        init_docs(self.repo)  # idempotent: the exclude is not added twice
        self.assertEqual(exclude.read_text().count(".docs\n"), 1)

    def test_commit_initialising_the_repository_also_excludes_docs(self):
        docs = self.repo / ".docs" / "plans"
        docs.mkdir(parents=True)
        (docs / "note.md").write_text("plan\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "?? .docs/")
        result = commit_docs(self.repo, job_id="abc123abc123")
        self.assertTrue(result["initialised"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(
            (self.repo / ".git" / "info" / "exclude").read_text().count(".docs\n"), 1)

    def test_init_on_a_folder_outside_any_git_repository_skips_the_exclude(self):
        # No enclosing Git repository: the folder is its own project root,
        # .docs is still created, and the exclude step is skipped silently
        # (there is no .git/info/exclude to write).
        plain = self.root / "plain-project"
        plain.mkdir()
        result = init_docs(plain)
        self.assertTrue(result["repository_initialised"])
        self.assertEqual(result["path"], str(plain / ".docs"))
        self.assertTrue((plain / ".docs" / "specs").is_dir())
        self.assertTrue((plain / ".docs" / ".git").is_dir())
        self.assertFalse((plain / ".git").exists())

    def test_init_creates_the_six_type_folders_and_their_own_repository(self):
        result = init_docs(self.repo)
        self.assertEqual(result["path"], str(self.repo / ".docs"))
        self.assertEqual(result["created"], list(DOCS_TYPES))
        self.assertEqual(list(DOCS_TYPES),
                         ["plans", "specs", "debug", "reports", "reviews", "handoff"])
        self.assertTrue(result["repository_initialised"])
        for name in DOCS_TYPES:
            self.assertTrue((self.repo / ".docs" / name).is_dir(), name)
        self.assertTrue((self.repo / ".docs" / ".git").is_dir())
        # .docs is its own repository, not part of the code repository
        self.assertEqual(git(self.repo / ".docs", "rev-parse", "--show-toplevel"),
                         str(self.repo / ".docs"))

    def test_second_init_changes_nothing_and_keeps_existing_documents(self):
        init_docs(self.repo)
        note = self.repo / ".docs" / "plans" / "note.md"
        note.write_text("# plan\nwritten against 9e3e1d1\n")
        result = init_docs(self.repo)
        self.assertEqual(result["created"], [])
        self.assertFalse(result["repository_initialised"])
        self.assertEqual(note.read_text(), "# plan\nwritten against 9e3e1d1\n")
        run = subprocess.run(["git", "-C", str(self.repo / ".docs"), "log"],
                             capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0, "init never creates a commit")

    def test_init_refuses_a_regular_file_named_docs_with_nothing_changed(self):
        (self.repo / ".docs").write_text("precious\n")
        with self.assertRaises(ValueError) as caught:
            init_docs(self.repo)
        self.assertIn("not a directory", str(caught.exception))
        self.assertEqual((self.repo / ".docs").read_text(), "precious\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "?? .docs")

    def test_init_follows_a_directory_symlink(self):
        target = self.root / "documents"
        target.mkdir()
        (self.repo / ".docs").symlink_to(target)
        result = init_docs(self.repo)
        self.assertTrue(result["repository_initialised"])
        self.assertTrue((target / "plans").is_dir())
        self.assertTrue((target / ".git").is_dir())

    def test_docs_commits_never_spawn_detached_git_maintenance(self):
        # The controller creates .docs repositories on the fly and commits
        # them (docs init / commit_docs / a job's completion); git 2.55 would
        # otherwise spawn a detached `git maintenance run --auto` after the
        # commit that can race any later cleanup of the project — the Errno
        # 66 teardown race documented in FolderFixtureGitMaintenanceTests.
        # The commit disables it with command-line configuration only, never
        # a setting written to any config file.
        init_docs(self.repo)
        (self.repo / ".docs" / "plans" / "note.md").write_text("plan\n")
        trace = self.root / "docs-maintenance-trace.jsonl"
        with mock.patch.dict(os.environ, {"GIT_TRACE2_EVENT": str(trace)}):
            self.assertTrue(commit_docs(self.repo, job_id="abc123abc123")["committed"])
        argvs = [json.loads(line).get("argv", [])
                 for line in trace.read_text().splitlines() if line.strip()]
        self.assertTrue(argvs)  # the traced commit itself ran
        commit_argv = next(argv for argv in argvs if "commit" in argv)
        self.assertIn("gc.auto=0", commit_argv)
        self.assertIn("maintenance.auto=false", commit_argv)
        for argv in argvs:
            self.assertNotIn("maintenance", argv,
                             f"the docs commit spawned background git maintenance: {argv}")
            self.assertNotIn("gc", argv,
                             f"the docs commit spawned background git gc: {argv}")
        config = (self.repo / ".docs" / ".git" / "config").read_text()
        self.assertNotIn("gc.auto", config, "command-line only; no config file is written")
        self.assertNotIn("maintenance.auto", config, "command-line only; no config file is written")

    def test_commit_records_new_documents_with_the_job_id(self):
        init_docs(self.repo)
        docs = self.repo / ".docs"
        (docs / "plans" / "note.md").write_text("plan\n")
        head = git(self.repo, "rev-parse", "HEAD")
        status = git(self.repo, "status", "--porcelain")
        result = commit_docs(self.repo, job_id="abc123abc123")
        self.assertTrue(result["committed"])
        self.assertIn("abc123abc123", result["message"])
        self.assertEqual(git(docs, "log", "-1", "--format=%s"), result["message"])
        self.assertIn("plans/note.md", git(docs, "ls-files"))
        # the code repository's HEAD, index and status are untouched
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "initial")

    def test_commit_uses_the_configured_identity_when_there_is_one(self):
        init_docs(self.repo)
        docs = self.repo / ".docs"
        git(docs, "config", "user.name", "Person")
        git(docs, "config", "user.email", "person@example.invalid")
        (docs / "reports" / "r.md").write_text("report\n")
        self.assertTrue(commit_docs(self.repo)["committed"])
        self.assertEqual(git(docs, "log", "-1", "--format=%an %ae"),
                         "Person person@example.invalid")

    def test_commit_falls_back_to_the_controller_identity_without_a_configured_one(self):
        init_docs(self.repo)
        docs = self.repo / ".docs"
        (docs / "plans" / "note.md").write_text("plan\n")
        home = self.root / "empty-home"
        home.mkdir()
        # No identity can come from anywhere on any host: HOME and
        # XDG_CONFIG_HOME point at empty task-owned directories, the system
        # and global config files are neutralized (GIT_CONFIG_NOSYSTEM, an
        # empty GIT_CONFIG_GLOBAL), and user.useConfigOnly makes git refuse
        # an auto-detected identity, so the fallback is exercised whatever
        # this machine's hostname is.
        (home / ".config").mkdir()
        global_config = home / "git-config"
        global_config.write_text("")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(global_config),
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "user.useConfigOnly", "GIT_CONFIG_VALUE_0": "true"})
        with mock.patch.dict(os.environ, env, clear=True):
            result = commit_docs(self.repo, job_id="abc123abc123")
        self.assertTrue(result["committed"])
        self.assertEqual(git(docs, "log", "-1", "--format=%an %ae"),
                         "agent-manager agent-manager@localhost")
        self.assertNotIn("[user]", (docs / ".git" / "config").read_text(),
                         "the fallback must never write Git config")

    def test_commit_is_a_quiet_no_op_with_nothing_to_commit(self):
        init_docs(self.repo)
        result = commit_docs(self.repo, job_id="abc123abc123")
        self.assertFalse(result["committed"])
        self.assertEqual(result["reason"], "nothing to commit")
        run = subprocess.run(["git", "-C", str(self.repo / ".docs"), "log"],
                             capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)

    def test_commit_without_a_docs_folder_creates_nothing(self):
        result = commit_docs(self.repo, job_id="abc123abc123")
        self.assertFalse(result["committed"])
        self.assertEqual(result["reason"], "no .docs")
        self.assertFalse((self.repo / ".docs").exists())

    def test_commit_initialises_a_missing_docs_repository_first(self):
        docs = self.repo / ".docs" / "plans"
        docs.mkdir(parents=True)
        (docs / "note.md").write_text("plan\n")
        result = commit_docs(self.repo, job_id="abc123abc123")
        self.assertTrue(result["initialised"])
        self.assertTrue(result["committed"])
        self.assertTrue((self.repo / ".docs" / ".git").is_dir())
        self.assertIn("abc123abc123", git(self.repo / ".docs", "log", "-1", "--format=%s"))

    def test_a_broken_docs_repository_never_becomes_the_code_repository(self):
        # A corrupt .docs/.git must not let git discover the enclosing code
        # repository and commit there instead: discovery stops at the project
        # root, and a .docs that does not resolve to its own repository is an
        # error before any add or commit runs.
        init_docs(self.repo)
        (self.repo / ".docs" / ".git" / "HEAD").write_text("garbage\n")
        (self.repo / "precious.txt").write_text("untracked\n")
        head = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(RuntimeError):
            commit_docs(self.repo, job_id="abc123abc123")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "initial")
        self.assertEqual((self.repo / "precious.txt").read_text(), "untracked\n")

    def test_exclude_drafts_also_adds_docs_once_and_keeps_existing_lines(self):
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("custom-ignored\n")
        self.folder.exclude_drafts()
        self.folder.exclude_drafts()
        text = exclude.read_text()
        self.assertEqual(text.count(".docs\n"), 1)
        self.assertEqual(text.count(".trypulacion/\n"), 1)
        self.assertIn("custom-ignored", text)

    def test_exclude_drafts_adds_docs_beside_an_existing_drafts_line(self):
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("# trypulacion stage drafts\n.trypulacion/\n")
        self.folder.exclude_drafts()
        text = exclude.read_text()
        self.assertEqual(text.count(".trypulacion/"), 1)
        self.assertEqual(text.count(".docs"), 1)

    def test_docs_content_stays_out_of_git_and_snapshots(self):
        self.folder.exclude_drafts()
        docs = self.repo / ".docs" / "plans"
        docs.mkdir(parents=True)
        (docs / "note.md").write_text("plan\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        base = self.folder.snapshot(f"{REF_PREFIX}/t/docs-base", "base", self.root / "scratch")
        self.assertNotIn(".docs/plans/note.md",
                         git(self.repo, "ls-tree", "-r", "--name-only", base))
        after = self.folder.snapshot(f"{REF_PREFIX}/t/docs-after", "after",
                                     self.root / "scratch", since=base)
        self.assertEqual(self.folder.diff(base, after), "")

    def test_a_docs_symlink_is_excluded_like_the_folder(self):
        target = self.root / "documents"
        target.mkdir()
        (target / "note.md").write_text("plan\n")
        (self.repo / ".docs").symlink_to(target)
        self.folder.exclude_drafts()
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        base = self.folder.snapshot(f"{REF_PREFIX}/t/docs-link", "base", self.root / "scratch")
        self.assertNotIn(".docs", git(self.repo, "ls-tree", "-r", "--name-only", base))


class SandboxTests(FolderTestCase):
    def test_profile_allows_roots_then_reprotects_git(self):
        profile = seatbelt_profile([self.repo], *Folder(self.repo).protected())
        self.assertIn(f'(subpath "{self.repo}")', profile)
        self.assertGreater(profile.index(f'(subpath "{self.repo / ".git" / "hooks"}")'),
                           profile.index("(allow file-write*"))

    def test_the_worker_profile_keeps_the_docs_folder_writable(self):
        # Item 2: the project's .docs sits inside the folder, so workers write
        # their working documents there without a grant — it must never land
        # on the denied list (the only denies are the protected paths).
        docs = self.repo / ".docs"
        dirs, files = Folder(self.repo).protected()
        self.assertNotIn(docs, dirs)
        self.assertNotIn(docs, files)
        profile = seatbelt_profile([self.repo], *Folder(self.repo).protected())
        for line in profile.splitlines():
            if line.startswith("(deny file-write"):
                self.assertNotIn(".docs", line)

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
    def test_docs_folder_is_writable_inside_the_real_sandbox(self):
        host_only.skip_unless_outer_host(
            self, why="a real nested sandbox-exec profile is needed")
        profile = seatbelt_profile([self.repo], *Folder(self.repo).protected())
        script = "mkdir -p .docs/plans && echo note > .docs/plans/note.md"
        run = subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, "/bin/sh", "-c", script],
                             cwd=self.repo, capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.repo / ".docs" / "plans" / "note.md").read_text(), "note\n")

    def test_profile_refuses_paths_that_could_end_the_string(self):
        odd = self.root / 'quote"dir'
        odd.mkdir()
        with self.assertRaises(BoundaryError):
            seatbelt_profile([odd])

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
    def test_seatbelt_enforces_the_boundary(self):
        host_only.skip_unless_outer_host(
            self, why="a real nested sandbox-exec profile is needed")
        profile = seatbelt_profile([self.repo], *Folder(self.repo).protected())
        script = (f"echo in > inside.txt; echo out > {self.outside}/out.txt; "
                  "echo hook > .git/hooks/pre-commit; git commit -qam 'from sandbox' --allow-empty")
        subprocess.run(["/usr/bin/sandbox-exec", "-p", profile, "/bin/sh", "-c", script],
                       cwd=self.repo, capture_output=True)
        self.assertTrue((self.repo / "inside.txt").exists())
        self.assertFalse((self.outside / "out.txt").exists())
        self.assertFalse((self.repo / ".git" / "hooks" / "pre-commit").exists())
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "from sandbox")

    def test_child_environment_drops_host_session_variables(self):
        host = {"CLAUDECODE": "1", "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/s", "PASEO_AGENT_ID": "a",
                "CODEX_SANDBOX": "seatbelt", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "t",
                "ORCA_PANE_KEY": "p1", "ORCA_USER_DATA_PATH": "/orca/data",
                "ORCA_AGENT_HOOK_TOKEN": "hook"}
        os.environ.update(host)
        try:
            env = child_env({"TMPDIR": "/t/"})
        finally:
            for key in host:
                os.environ.pop(key)
        self.assertFalse(set(host) & set(env))
        self.assertEqual(env["TMPDIR"], "/t/")
        self.assertIn("PATH", env)

    def test_child_environment_restores_the_callers_pythonpath(self):
        # AM-009: a controller runner injects its checkout into PYTHONPATH and
        # records the caller's original value in the carrier. child_env restores
        # that value (an empty carrier means it was unset, so the injected path
        # must not reach worker shells) and drops the carrier itself.
        saved = os.environ.pop("PYTHONPATH", None)
        saved_carrier = os.environ.pop(PARENT_PYTHONPATH, None)
        try:
            os.environ.update({"PYTHONPATH": "/ctrl/checkout", PARENT_PYTHONPATH: ""})
            env = child_env()
            self.assertNotIn("PYTHONPATH", env)
            self.assertNotIn(PARENT_PYTHONPATH, env)
            os.environ[PARENT_PYTHONPATH] = "/user/lib"
            env = child_env()
            self.assertEqual(env["PYTHONPATH"], "/user/lib")
            self.assertNotIn(PARENT_PYTHONPATH, env)
            # Without a carrier, PYTHONPATH is the caller's own value and survives.
            os.environ.pop(PARENT_PYTHONPATH)
            self.assertEqual(child_env()["PYTHONPATH"], "/ctrl/checkout")
        finally:
            for key, value in (("PYTHONPATH", saved), (PARENT_PYTHONPATH, saved_carrier)):
                if value is not None:
                    os.environ[key] = value
                else:
                    os.environ.pop(key, None)

    def test_runner_env_carries_the_callers_pythonpath(self):
        # Both controller launchers (the detached worker runner and the headless
        # watch runner) launch through runner_env: this checkout becomes
        # importable while the caller's PYTHONPATH travels in the carrier.
        saved = os.environ.pop("PYTHONPATH", None)
        saved_carrier = os.environ.pop(PARENT_PYTHONPATH, None)
        try:
            os.environ["PYTHONPATH"] = "/user/lib"
            env = runner_env("/ctrl/checkout")
            self.assertEqual(env["PYTHONPATH"], "/ctrl/checkout")
            self.assertEqual(env[PARENT_PYTHONPATH], "/user/lib")
            del os.environ["PYTHONPATH"]
            self.assertEqual(runner_env("/ctrl/checkout")[PARENT_PYTHONPATH], "")
            # A nested launch (a runner started from an injected runner) keeps
            # the original carrier instead of redefining it as the checkout.
            os.environ.update({"PYTHONPATH": "/ctrl/checkout", PARENT_PYTHONPATH: "/user/lib"})
            self.assertEqual(runner_env("/ctrl/checkout")[PARENT_PYTHONPATH], "/user/lib")
        finally:
            for key, value in (("PYTHONPATH", saved), (PARENT_PYTHONPATH, saved_carrier)):
                if value is not None:
                    os.environ[key] = value
                else:
                    os.environ.pop(key, None)

    def test_grants_refuse_broad_or_runtime_paths(self):
        runtime = self.root / "home" / ".runtime"
        (runtime / "calls").mkdir(parents=True)
        link = self.root / "link"
        link.symlink_to(runtime)
        for bad in ("/", str(Path.home()), "relative/path", runtime, runtime / "calls",
                    self.root / "home", link):
            with self.assertRaises(BoundaryError, msg=str(bad)):
                check_grant(bad, runtime)
        self.assertEqual(check_grant(self.outside, runtime), self.outside)


class PresetTests(FolderTestCase):
    """The bundled worker presets (Task 7): expanding a stage's `preset`
    field and the CLI's tools precedence need no sandbox, so these also run
    inside a worker boundary; the real preset calls live in the outer-host
    WorkerCallTests/IntegratedWorkerTests classes."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.home / "scratch")).save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def test_preset_fills_role_skills_tools(self):
        resource = Path(worker_module.__file__).resolve().parent / "resources" / "presets.json"
        self.assertEqual(json.loads(resource.read_text()), EXPECTED_PRESETS)  # the four exact presets
        for name, preset in EXPECTED_PRESETS.items():
            stage, tools = worker_module.apply_preset({**STAGE, "preset": name})
            self.assertNotIn("preset", stage, name)
            self.assertEqual(stage["role"], preset["role"], name)
            self.assertEqual(stage["skills"], preset["skills"], name)
            self.assertEqual(tools, preset["tools"], name)
            checked = check_stage(stage)  # the expanded stage validates like a hand-written one
            self.assertEqual((checked["role"], checked["skills"]),
                             (preset["role"], preset["skills"]), name)
        stage, tools = worker_module.apply_preset(STAGE)  # no preset: unchanged, no tools
        self.assertEqual(stage, STAGE)
        self.assertIsNone(tools)

    def test_explicit_fields_override_preset(self):
        stage, tools = worker_module.apply_preset({**STAGE, "preset": "debugger", "role": "verify",
                                                   "skills": ["ecc:change-impact"]})
        self.assertEqual((stage["role"], stage["skills"]), ("verify", ["ecc:change-impact"]))
        self.assertEqual(tools, EXPECTED_PRESETS["debugger"]["tools"])  # the preset still names the tools
        stage, _ = worker_module.apply_preset({**STAGE, "preset": "implementer", "skills": []})
        self.assertEqual(stage["skills"], [])  # an explicit empty selection wins too
        self.assertEqual(stage["role"], "implement")

    def test_unknown_preset_rejected(self):
        for caller in (worker_module.apply_preset, check_stage):
            with self.assertRaisesRegex(ValueError, "implementer.*debugger.*investigator.*verifier"):
                caller({**STAGE, "preset": "architect"})
        # A known preset passes check_stage, which drops the field (apply_preset expands it).
        self.assertNotIn("preset", check_stage({**STAGE, "preset": "implementer"}))

    def test_cli_tools_override_preset(self):
        stage = self.repo / ".trypulacion" / "stages" / "preset.json"
        stage.parent.mkdir(parents=True, exist_ok=True)
        stage.write_text(json.dumps({**STAGE, "preset": "verifier"}))
        with mock.patch.object(self.workers, "start", return_value={"status": "started"}) as start, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.worker_command(cli.parser().parse_args(
                ["worker", "start", "--folder", str(self.repo), "--stage", str(stage), "--tools", "read,bash"]), self.workers), 0)
            self.assertEqual(start.call_args.args[2], ["read", "bash"])  # --tools beats the preset
            self.assertEqual(cli.worker_command(cli.parser().parse_args(
                ["worker", "start", "--folder", str(self.repo), "--stage", str(stage)]), self.workers), 0)
            self.assertIsNone(start.call_args.args[2])  # absent: the preset's tools apply in start()

    def test_start_uses_preset_tools_only_without_explicit_tools(self):
        Config(profile="manager", integration_mode="superpowers", scratch_dir=str(self.home / "scratch")).save(self.home / "config.json")
        workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        (self.repo / '.dev-repo.json').write_text('{invalid')
        bundled = {"implementer": {"role": "implement", "skills": [], "tools": ["read", "not-a-tool"]}}
        fake = types.SimpleNamespace(Popen=mock.Mock(), run=subprocess.run, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT)
        with mock.patch.object(worker_module, "PRESETS", bundled), mock.patch.object(worker_module, "subprocess", fake):
            with self.assertRaisesRegex(ValueError, "not-a-tool"):  # the preset's tools reached check_tools
                workers.start(self.repo, {**STAGE, "preset": "implementer"})
            result = workers.start(self.repo, {**STAGE, "preset": "implementer"}, tools=["read", "bash"])
        self.assertEqual(result["status"], "needs_setup")  # explicit tools won; only the sources are missing

    def test_explicit_empty_tools_keep_the_profile_default_not_the_preset(self):
        # The presets apply only to an absent tools choice (tools=None); an
        # explicit empty selection keeps its pre-preset meaning — the profile's
        # default, never the preset's tools.
        Config(profile="manager", integration_mode="superpowers", scratch_dir=str(self.home / "scratch")).save(self.home / "config.json")
        workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        (self.repo / '.dev-repo.json').write_text('{invalid')
        bundled = {"implementer": {"role": "implement", "skills": [], "tools": ["read", "not-a-tool"]}}
        fake = types.SimpleNamespace(Popen=mock.Mock(), run=subprocess.run, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT)
        with mock.patch.object(worker_module, "PRESETS", bundled), mock.patch.object(worker_module, "subprocess", fake):
            result = workers.start(self.repo, {**STAGE, "preset": "implementer"}, tools=[])
        self.assertEqual(result["status"], "needs_setup")  # no tool error: the profile default was used
        self.assertNotIn("not-a-tool", result.get("reason", ""))

    def test_configured_scratch_is_within_profile_home(self):
        self.assertTrue(self.workers.scratch_root.is_relative_to(self.home))

    def test_headless_plan_schema_stays_without_presets(self):
        # Headless plans never get presets: the strict stage schema is unchanged,
        # so a plan stage carrying the field is refused.
        stage = {"title": "t", "task": "x", "acceptance": "y", "worker_tools": ["read"],
                 "required_tools": [], "worker_cwd": "", "worker_runtime": "pi",
                 "role": "implement", "skills": [], "checks": []}
        validate(stage, STAGE_V2_SCHEMA)
        with self.assertRaises(ValueError):
            validate({**stage, "preset": "implementer"}, STAGE_V2_SCHEMA)

    def test_presets_json_is_declared_package_data(self):
        # The resource must ride along in built distributions: the package-data
        # patterns of pyproject.toml include the JSON resource directory.
        pyproject = tomllib.loads(
            (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("resources/*.json", pyproject["tool"]["setuptools"]["package-data"]["agent_harness"])


class ProjectChecksTests(FolderTestCase):
    """The project's default checks (Task 8): `.trypulacion/checks.json` at
    the repository top level is validated like a stage's own checks, merged
    ahead of them for implement/verify calls, and denied to every sandboxed
    write whether or not it exists yet. These need no sandbox (the runner spawn
    is mocked where a real launch would happen); the real sandboxed runs are
    the outer-host WorkerCallTests/IntegratedWorkerTests classes."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        self.checks_file = self.repo / ".trypulacion" / "checks.json"

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def write_checks(self, document):
        self.checks_file.parent.mkdir(parents=True, exist_ok=True)
        self.checks_file.write_text(document if isinstance(document, str) else json.dumps(document))

    def stage_file(self, stage):
        path = self.repo / ".trypulacion" / "stages" / "project-checks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stage))
        return path

    @contextlib.contextmanager
    def spawn_mocked(self):
        """start() with only its runner spawn mocked: the recorded call spec is
        observable without a real detached runner. worker.py's subprocess name
        is swapped wholesale (the established pattern), so Folder's own git
        subprocess.run keeps working."""
        real = worker_module.subprocess
        spawn = mock.Mock(return_value=types.SimpleNamespace(pid=4242))
        worker_module.subprocess = types.SimpleNamespace(
            Popen=spawn, run=real.run, DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        try:
            yield spawn
        finally:
            worker_module.subprocess = real

    def launched(self, stage, folder=None, **options):
        """A real start() with the spawn mocked, so the recorded spec shows
        exactly what start() would launch (the headless engine dispatches
        through this same start())."""
        with self.spawn_mocked():
            result = self.workers.start(folder or self.repo, stage, **options)
        self.assertEqual(result["status"], "started", result)
        _, spec, _ = self.workers.read(result["call_id"])
        return spec

    def test_project_checks_file_is_validated(self):
        self.assertEqual(worker_module.read_project_checks(self.repo), [])  # absent: no project checks
        self.write_checks({"checks": ["make test", "python -m unittest"]})
        self.assertEqual(worker_module.read_project_checks(self.repo), ["make test", "python -m unittest"])
        self.write_checks({"checks": []})
        self.assertEqual(worker_module.read_project_checks(self.repo), [])  # none is a valid choice
        for bad in ("{ not json", "[]", '{"commands": []}', '{"checks": "make test"}',
                    '{"checks": [1]}', '{"checks": [""]}', '{"checks": ["   "]}',
                    '{"checks": ["' + "x" * 2001 + '"]}',
                    '{"checks": ["a", "b", "c", "d", "e", "f", "g", "h", "i"]}'):
            with self.subTest(file=bad[:40]):
                self.write_checks(bad)
                with self.assertRaises(ValueError) as refused:
                    worker_module.read_project_checks(self.repo)
                self.assertIn(str(self.checks_file), str(refused.exception))  # the file is named

    def test_effective_checks_merge_dedupe_and_cap(self):
        self.write_checks({"checks": ["p1", "p2", "shared"]})
        self.assertEqual(worker_module.effective_checks(
            self.repo, {**STAGE, "checks": ["own", "shared"]}),
            ["p1", "p2", "shared", "own"])  # project first, stage's own after, no duplicate
        self.assertEqual(worker_module.effective_checks(
            self.repo, {**STAGE, "role": "investigate", "checks": ["own"]}), ["own"])  # ignored
        self.assertEqual(worker_module.effective_checks(
            self.repo, {**STAGE, "role": "task_review", "checks": ["own"]}), ["own"])  # ignored
        self.assertEqual(worker_module.effective_checks(
            self.repo, {**STAGE, "preset": "investigator", "checks": ["own"]}), ["own"])
        self.assertEqual(worker_module.effective_checks(self.repo, "not a stage"), [])
        self.write_checks({"checks": ["p1", "p2", "p3"]})
        # The exact boundary: 3 project + 5 stage distinct commands merge to 8.
        self.assertEqual(worker_module.effective_checks(
            self.repo, {**STAGE, "preset": "verifier", "checks": ["s1", "s2", "s3", "s4", "s5"]}),
            ["p1", "p2", "p3", "s1", "s2", "s3", "s4", "s5"])
        # Duplicates keep an over-long combination within the limit instead of
        # refusing: 8 project + a stage that only repeats them stays 8.
        self.write_checks({"checks": [f"p{i}" for i in range(1, 9)]})
        self.assertEqual(worker_module.effective_checks(
            self.repo, {**STAGE, "checks": ["p8", "p1"]}),
            [f"p{i}" for i in range(1, 9)])
        # More than 8 distinct commands never truncate: the start is refused
        # naming the project checks file, so no stage acceptance check is
        # silently dropped.
        self.write_checks({"checks": ["p1", "p2", "p3"]})
        with self.assertRaises(ValueError) as refused:
            worker_module.effective_checks(
                self.repo, {**STAGE, "checks": [f"s{i}" for i in range(1, 7)]})
        self.assertIn(str(self.checks_file), str(refused.exception))  # names the project file
        self.checks_file.unlink()
        self.assertEqual(worker_module.effective_checks(self.repo, {**STAGE, "checks": ["own"]}), ["own"])

    def test_merged_overflow_refuses_start_and_cli_before_launch(self):
        self.write_checks({"checks": ["p1", "p2", "p3"]})
        with self.spawn_mocked(), self.assertRaises(ValueError) as refused:
            self.workers.start(self.repo, {**STAGE, "checks": [f"s{i}" for i in range(1, 7)]})
        self.assertIn(str(self.checks_file), str(refused.exception))
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])  # refused before any call
        loop = mock.Mock()
        loop.start.return_value = {"status": "started", "call_id": "a" * 12, "loop_id": "b" * 12}
        with mock.patch.object(self.workers, "start") as plain, \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(ValueError) as cli_refused:
            plain.return_value = {"status": "started", "call_id": "a" * 12}
            cli.worker_command(cli.parser().parse_args(
                ["worker", "start", "--folder", str(self.repo),
                 "--stage", str(self.stage_file({**STAGE, "checks": [f"s{i}" for i in range(1, 7)]}))]),
                self.workers, loop)
        plain.assert_not_called()
        loop.start.assert_not_called()  # no launch of either kind
        self.assertIn(str(self.checks_file), str(cli_refused.exception))

    def test_malformed_raw_stage_checks_refuse_without_traceback(self):
        # The CLI helper meets raw stages before start() validates them: wrong
        # shapes must refuse with the established ValueError, never a TypeError
        # from the dedupe, and never a launch.
        for stage in ({**STAGE, "checks": [{}]}, {**STAGE, "checks": "make test"},
                      {**STAGE, "checks": [1]}, {**STAGE, "checks": ["ok", None]},
                      {**STAGE, "checks": ["ok"], "title": " "}):
            with self.subTest(stage=stage):
                with self.assertRaises(ValueError) as refused:
                    worker_module.effective_checks(self.repo, stage)
                self.assertTrue(str(refused.exception).strip())  # an established message, not a crash
        loop = mock.Mock()
        loop.start.return_value = {"status": "started", "call_id": "a" * 12, "loop_id": "b" * 12}
        with mock.patch.object(self.workers, "start") as plain, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
            plain.return_value = {"status": "started", "call_id": "a" * 12}
            cli.worker_command(cli.parser().parse_args(
                ["worker", "start", "--folder", str(self.repo),
                 "--stage", str(self.stage_file({**STAGE, "checks": [{}]}))]),
                self.workers, loop)
        plain.assert_not_called()
        loop.start.assert_not_called()

    def test_project_checks_prepended(self):
        self.write_checks({"checks": ["make test", "python -m unittest discover"]})
        spec = self.launched({**STAGE, "checks": ["make test", "npm test"]})
        self.assertEqual(spec["stage"]["checks"],
                         ["make test", "python -m unittest discover", "npm test"])
        spec = self.launched(STAGE)  # project checks alone still run
        self.assertEqual(spec["stage"]["checks"], ["make test", "python -m unittest discover"])
        # A preset resolves the role first: a verify call (whose skills need
        # superpowers mode) merges them too.
        resolved = {"role": "verify", "tools": ["read"], "memory_dir": None, "skills": [],
                    "environment": {}, "version": 2}
        with mock.patch.object(self.workers.integrations, "prepare", return_value=resolved):
            spec = self.launched({**STAGE, "preset": "verifier"}, mode="superpowers")
        self.assertEqual(spec["stage"]["role"], "verify")
        self.assertEqual(spec["stage"]["checks"], ["make test", "python -m unittest discover"])
        (self.repo / "pkg").mkdir()
        spec = self.launched(STAGE, folder=self.repo / "pkg")  # a subfolder call
        self.assertEqual(spec["stage"]["checks"],
                         ["make test", "python -m unittest discover"])  # the file is read at the top level

    def test_pinned_integration_records_active_plugins(self):
        manifest = {"role": "implement", "tools": ["read"], "memory_dir": None, "skills": [],
                    "environment": {}, "version": 2, "sources": {"ponytail": {}, "pi_memory": {}},
                    "worker_output_filter": {"enabled": False}}
        with mock.patch.object(self.workers.integrations, 'verify'):
            spec = self.launched(STAGE, tools=['read'], mode='superpowers', integration_manifest=manifest)
        self.assertEqual(spec['plugins'], ['ponytail', 'pi_memory'])

    def test_project_can_enable_plugin_with_legacy_global_profile(self):
        path = self.repo / '.trypulacion' / 'config.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({'plugins': {'ecc': {'enabled': True}}}))
        spec = self.launched({**STAGE, 'role': 'verify'}, tools=['read'])
        self.assertEqual(spec['integration_mode'], 'superpowers')

    def test_explicit_rtk_switch_is_applied_in_legacy_profile(self):
        path = self.repo / '.trypulacion' / 'config.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({'plugins': {'rtk': {'enabled': True}}}))
        spec = self.launched(STAGE, tools=['read'])
        self.assertEqual(spec['integration_mode'], 'superpowers')

    def test_role_runs_when_all_plugin_sources_are_absent(self):
        spec = self.launched({**STAGE, 'role': 'verify', 'skills': []}, tools=['read'])
        self.assertEqual(spec['plugins'], [])
        self.assertEqual(spec['integrations']['skills'], [])

    def test_start_reports_missing_optional_plugins(self):
        with self.spawn_mocked():
            result = self.workers.start(self.repo, {**STAGE, 'role': 'verify'}, tools=['read'])
        self.assertEqual(result['status'], 'started')
        self.assertTrue(any('superpowers' in warning for warning in result['warnings']))

    def test_project_graph_switch_enables_worker_graph_store(self):
        path = self.repo / '.trypulacion' / 'config.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({'plugins': {'graphify': {'enabled': True}}}))
        graph = mock.Mock()
        graph.prepare.return_value = {'status': 'unavailable', 'reason': 'fixture'}
        with mock.patch.object(worker_module, 'GraphStore', return_value=graph), \
                mock.patch.object(self.workers, '_stage_binding_reuse', return_value=None):
            result = self.workers.prepare_call_graph(Folder(self.repo), 'base', 'implement')
        self.assertEqual(result['status'], 'unavailable')

    def test_unavailable_graph_is_removed_from_launched_call(self):
        from tests.test_integrations import integration_fixture
        fixture = self.root / 'plugin-fixture'
        fixture.mkdir()
        cfg, fixture_repo, _, _ = integration_fixture(fixture)
        (self.repo / '.dev-repo.json').write_text((fixture_repo / '.dev-repo.json').read_text())
        cfg.graphify = {'enabled': True}
        cfg.scratch_dir = str(self.root / 'scratch')
        self.workers.cfg = self.workers.integrations.cfg = cfg
        stage = {**STAGE, 'skills': ['ecc:error-handling', worker_module.HARNESS_SKILL]}
        for late in (False, True):
            with self.subTest(late=late):
                graphs = ([{'status': 'ready', 'record': {'binding': 'fixture'}},
                           {'status': 'unavailable', 'reason': 'offline'}] if late else
                          [{'status': 'unavailable', 'reason': 'offline'}])
                with mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')}), \
                        self.spawn_mocked(), mock.patch.object(self.workers, 'prepare_call_graph', side_effect=graphs):
                    result = self.workers.start(self.repo, stage, tools=['read'],
                                                **({'_before_launch': lambda grants: None} if late else {}))
                self.assertEqual(result['status'], 'started', result)
                self.assertTrue(any('graph' in warning.lower() and 'offline' in warning
                                    for warning in result.get('warnings', [])))
                call_dir, spec, _ = self.workers.read(result['call_id'])
                manifest = spec['integrations']
                self.assertEqual(json.loads((call_dir / 'integrations.json').read_text()), manifest)
                self.assertNotIn('graphify', spec['plugins'])
                self.assertNotIn('graph', spec)
                self.assertEqual(spec['graph_unavailable'], {'status': 'unavailable', 'reason': 'offline'})
                self.assertNotIn(worker_module.HARNESS_SKILL, spec['stage']['skills'])
                self.assertNotIn(worker_module.HARNESS_SKILL, manifest['skills'])
                self.assertIn('ecc:error-handling', manifest['skills'])
                self.assertTrue(any('error-handling' in path for path in manifest['skill_paths']))
                self.assertTrue(any('pi-memory' in path for path in manifest['native_extensions']))
                self.assertNotIn('graph_query', spec['tools'])
                self.assertNotIn('graph_query', manifest['tools'])
                self.assertFalse(any('graphify-query' in path for path in manifest['skill_paths']))
                self.assertFalse(any('graph-query-extension' in path for path in manifest['native_extensions']))
                self.assertFalse(any('graph-query-extension' in flag or 'graphify-query' in flag
                                     for flag in manifest['worker_flags']))
                self.assertFalse(any(key.startswith('AGENT_MANAGER_GRAPH_') for key in manifest.get('environment', {})))
                self.workers.integrations.verify(manifest)

    def test_missing_graph_interpreter_runs_without_graph(self):
        from tests.test_integrations import integration_fixture
        fixture = self.root / 'plugin-fixture'
        fixture.mkdir()
        cfg, _, _, _ = integration_fixture(fixture)
        cfg.graphify = {'enabled': True, 'python': str(self.root / 'missing-python')}
        cfg.scratch_dir = str(self.root / 'scratch')
        self.workers.cfg = self.workers.integrations.cfg = cfg
        with mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')}), self.spawn_mocked():
            result = self.workers.start(self.repo, {**STAGE, 'skills': [worker_module.HARNESS_SKILL]},
                                        tools=['read'])
        self.assertEqual(result['status'], 'started', result)
        _, spec, _ = self.workers.read(result['call_id'])
        self.assertEqual(spec['graph_unavailable']['status'], 'unavailable')
        self.assertNotIn('graph_query', spec['tools'])
        self.assertNotIn(worker_module.HARNESS_SKILL, spec['integrations']['skills'])

    def test_unavailable_graph_does_not_change_pinned_manifest(self):
        from tests.test_integrations import integration_fixture
        fixture = self.root / 'plugin-fixture'
        fixture.mkdir()
        cfg, _, memory, _ = integration_fixture(fixture)
        cfg.graphify = {'enabled': True}
        cfg.scratch_dir = str(self.root / 'scratch')
        self.workers.cfg = self.workers.integrations.cfg = cfg
        stage = {**STAGE, 'skills': [worker_module.HARNESS_SKILL]}
        with mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')}):
            manifest = self.workers.integrations.prepare(self.repo, self.repo, 'implement',
                                                         stage['skills'], ['read'], [memory])
            manifest['plugins'].append('graphify')
            original = json.loads(json.dumps(manifest))
            with self.spawn_mocked(), mock.patch.object(self.workers, 'prepare_call_graph',
                                                        return_value={'status': 'unavailable', 'reason': 'offline'}):
                result = self.workers.start(self.repo, stage, tools=['read'], integration_manifest=manifest)
        self.assertEqual(result['status'], 'started', result)
        self.assertEqual(manifest, original)
        _, spec, _ = self.workers.read(result['call_id'])
        self.assertNotIn('graphify', spec['integrations']['plugins'])
        self.assertNotIn('graph_query', spec['tools'])

    def test_invalid_checks_file_refuses_start(self):
        self.write_checks("{ not json")
        with self.spawn_mocked(), self.assertRaises(ValueError) as refused:
            self.workers.start(self.repo, STAGE)
        self.assertIn(str(self.checks_file), str(refused.exception))
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])  # refused before any call

    def test_project_checks_ignored_for_investigate_and_review(self):
        self.write_checks("{ not json")  # an invalid file never refuses the roles that ignore it
        Config(profile="manager", integration_mode="superpowers",
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        (self.repo / '.dev-repo.json').write_text('{invalid')
        for role in ("investigate", "task_review"):
            with self.subTest(role=role):
                with self.spawn_mocked():
                    result = workers.start(self.repo, {**STAGE, "role": role})
                self.assertEqual(result["status"], "needs_setup", result)  # not the checks-file refusal
                self.assertNotIn(str(self.checks_file), result.get("reason", ""))
        with self.assertRaises(ValueError) as refused:  # verify reads the file like implement
            workers.start(self.repo, {**STAGE, "role": "verify"})
        self.assertIn(str(self.checks_file), str(refused.exception))

    def test_checks_file_is_protected_whether_it_exists_or_not(self):
        self.assertFalse(self.checks_file.exists())
        dirs, files = Folder(self.repo).protected()
        self.assertIn(self.checks_file, files)  # protected before it ever exists
        profile = seatbelt_profile([self.repo], dirs, files)
        self.assertGreater(profile.index(f'(literal "{self.checks_file}")'),
                           profile.index("(allow file-write*"))
        self.write_checks({"checks": ["true"]})
        self.assertIn(self.checks_file, Folder(self.repo).protected()[1])  # and once it exists

    def routed(self, *argv):
        """Run `worker start` with both launch paths mocked; returns (loop, plain)."""
        loops = mock.Mock()
        loops.start.return_value = {"status": "started", "call_id": "a" * 12, "loop_id": "b" * 12}
        plain = mock.Mock(return_value={"status": "started", "call_id": "a" * 12})
        self.workers.start = plain
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.worker_command(cli.parser().parse_args(
                ["worker", "start", "--folder", str(self.repo), *argv]), self.workers, loops), 0)
        return loops.start, plain

    def test_grouped_checked_start_routes_to_loop(self):
        self.write_checks({"checks": ["make test"]})
        loop, plain = self.routed("--stage", str(self.stage_file(STAGE)), "--group", "g", "--task", "t",
                                  "--no-task-review", "--fix-rounds", "2")
        loop.assert_called_once()
        plain.assert_not_called()
        self.assertEqual(loop.call_args.kwargs["group"], "g")
        self.assertEqual(loop.call_args.kwargs["task"], "t")
        self.assertFalse(loop.call_args.kwargs["task_review"])

    def test_grouped_start_without_checks_or_spec_is_plain(self):
        loop, plain = self.routed("--stage", str(self.stage_file(STAGE)), "--group", "g", "--task", "t")
        loop.assert_not_called()
        plain.assert_called_once()

    def test_grouped_start_with_spec_routes_to_task_review(self):
        loop, plain = self.routed("--stage", str(self.stage_file(STAGE)), "--group", "g", "--task", "t",
                                  "--review-spec", str(self.root / "approved.md"))
        loop.assert_called_once()
        plain.assert_not_called()
        self.assertTrue(loop.call_args.kwargs["task_review"])

    def test_project_only_checks_select_the_fix_loop(self):
        self.write_checks({"checks": ["make test"]})
        loop, plain = self.routed("--stage", str(self.stage_file(STAGE)))
        loop.assert_called_once()  # project-only checks, positive default fix rounds
        plain.assert_not_called()

    def test_project_only_checks_at_zero_rounds_stay_a_plain_checked_call(self):
        self.write_checks({"checks": ["make test"]})
        loop, plain = self.routed("--stage", str(self.stage_file(STAGE)), "--fix-rounds", "0")
        plain.assert_called_once()
        loop.assert_not_called()
        loop, plain = self.routed("--stage", str(self.stage_file({**STAGE, "checks": ["true"]})),
                                  "--fix-rounds", "0")  # the stage's own checks too
        plain.assert_called_once()
        loop.assert_not_called()

    def test_preset_roles_decide_whether_project_checks_apply(self):
        self.write_checks({"checks": ["make test"]})
        loop, plain = self.routed("--stage", str(self.stage_file({**STAGE, "preset": "investigator"})))
        plain.assert_called_once()  # investigate ignores the project checks: no loop
        loop.assert_not_called()
        loop, plain = self.routed("--stage", str(self.stage_file({**STAGE, "preset": "verifier"})))
        loop.assert_called_once()  # verify (resolved through the preset) merges them: a loop
        plain.assert_not_called()

    def test_stage_checks_without_project_file_still_select_a_loop(self):
        loop, plain = self.routed("--stage", str(self.stage_file({**STAGE, "checks": ["true"]})))
        loop.assert_called_once()
        plain.assert_not_called()
        loop, plain = self.routed("--stage", str(self.stage_file(STAGE)))  # nothing at all: plain
        plain.assert_called_once()
        loop.assert_not_called()

    def test_invalid_project_checks_file_refuses_the_cli_start(self):
        self.write_checks("[]{")
        with mock.patch.object(self.workers, "start") as plain, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(ValueError) as refused:
            plain.return_value = {"status": "started", "call_id": "a" * 12}
            cli.worker_command(cli.parser().parse_args(
                ["worker", "start", "--folder", str(self.repo), "--stage", str(self.stage_file(STAGE))]),
                self.workers, mock.Mock())
        plain.assert_not_called()  # the refusal came before any launch
        self.assertIn(str(self.checks_file), str(refused.exception))


class ResumePresetTests(FolderTestCase):
    """Task 7's review follow-up (fixed in Task 8): resume() expands a
    replacement stage's preset before its unchanged-role guard, so a
    preset-only stage cannot change a continued conversation's role. The
    guard fires before anything launches, so these need no sandbox; the real
    resumed calls are the outer-host IntegratedWorkerTests."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager", integration_mode="superpowers",
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        self.integrations = {"role": "implement", "version": 2,
                             "skills": ["superpowers:test-driven-development"]}
        self.call_id = "aaaaaaaaaaaa"
        call_dir = self.workers.calls / self.call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": self.call_id, "folder": str(self.repo), "repository": str(self.repo),
             "cwd": str(self.repo), "stage": {"title": "Write greeting",
                                              "task": "Create greeting.txt",
                                              "acceptance": "greeting.txt contains hello",
                                              "role": "implement",
                                              "skills": ["superpowers:test-driven-development"]},
             "tools": ["read", "bash", "remember", "recall", "mcp"], "requires": [],
             "writable_paths": [], "model": "glm-5.3", "effort": "max", "base": "b" * 40,
             "created_at": time.time(), "resume": None, "worker_runtime": "pi",
             "integration_mode": "superpowers", "integrations": self.integrations}))
        session = self.workers.session_dir(self.call_id) / "conversation.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text("{}\n")
        self.workers.write_status(call_dir, state="finished", session=str(session),
                                  created_at=time.time())

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def resumed_with(self, stage):
        """resume() with start() mocked; returns the mock and its call."""
        with mock.patch.object(self.workers, "start") as started:
            started.return_value = {"status": "started", "call_id": "bbbbbbbbbbbb"}
            result = self.workers.resume(self.call_id, "Once more", stage=stage)
        return started, result

    def test_new_manifest_without_memory_does_not_add_memory_tools_on_resume(self):
        from agent_harness.runtimes import get
        adapter = get('pi')
        integration = {'version': 2, 'plugins': ['superpowers'], 'memory_dir': None}
        self.assertEqual(adapter.resumed_tools(['read'], integration, {'role': 'implement'}), ['read'])
        del integration['plugins']
        self.assertIn('remember', adapter.resumed_tools(['read'], integration, {'role': 'implement'}))

    def test_a_preset_only_replacement_cannot_change_the_role(self):
        replacement = {"title": "Check it", "task": "Verify the greeting",
                       "acceptance": "greeting still there", "preset": "verifier"}
        with mock.patch.object(self.workers, "start") as started:
            with self.assertRaisesRegex(IntegrationError, "cannot change roles"):
                self.workers.resume(self.call_id, "Now verify it", stage=replacement)
        started.assert_not_called()

    def test_a_preset_only_same_role_resume_expands_and_pins(self):
        replacement = {"title": "Write greeting", "task": "Create greeting.txt",
                       "acceptance": "greeting.txt contains hello", "preset": "implementer"}
        started, result = self.resumed_with(replacement)
        self.assertEqual(result["call_id"], "bbbbbbbbbbbb")
        started.assert_called_once()
        args, kwargs = started.call_args
        self.assertEqual(args[1]["role"], "implement")  # the preset expanded before the guard
        self.assertEqual(args[1]["skills"], ["superpowers:test-driven-development"])
        self.assertNotIn("preset", args[1])
        self.assertEqual(kwargs["integration_manifest"], self.integrations)  # pinned integrations kept

    def test_a_preset_with_different_skills_gets_a_fresh_integration(self):
        replacement = {"title": "Debug it", "task": "Find the cause",
                       "acceptance": "cause named", "preset": "debugger"}
        started, result = self.resumed_with(replacement)
        self.assertEqual(result["call_id"], "bbbbbbbbbbbb")  # same role: allowed
        args, kwargs = started.call_args
        self.assertEqual(args[1]["role"], "implement")
        self.assertEqual(args[1]["skills"],
                         ["superpowers:systematic-debugging", "superpowers:test-driven-development",
                          "superpowers:verification-before-completion"])
        self.assertIsNone(kwargs["integration_manifest"])  # a changed selection prepares fresh



class StageCheckGateTests(FolderTestCase):
    """The stage-check gate needs no sandbox: only a worker report whose
    completion is the literal boolean true may run the checks, and a pending
    stop request must prevent every check launch (harness_issues/005, 006)."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def spec(self, checks=("true",)):
        return {"call_id": "aaaaaaaaaaaa", "folder": str(self.repo), "cwd": str(self.repo),
                "writable_paths": [],
                "stage": {"title": "t", "task": "x", "acceptance": "y", "checks": list(checks)}}

    def call_dir(self):
        path = self.store.root / "calls" / "aaaaaaaaaaaa"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @contextlib.contextmanager
    def recorded_launches(self, on_launch):
        """Run run_checks with worker.py's subprocess.Popen and stop_worker
        replaced by recorders, so no real shell command can execute."""
        launches, stops = [], []

        class FinishedProc:
            returncode = 0

            def poll(self):
                return 0

        def fake_popen(command, **kwargs):
            launches.append(command[-1])
            on_launch()
            return FinishedProc()

        def fake_stop(proc):
            stops.append(proc)

        real_subprocess, real_stop = worker_module.subprocess, worker_module.stop_worker
        worker_module.subprocess = types.SimpleNamespace(
            Popen=fake_popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT)
        worker_module.stop_worker = fake_stop
        try:
            yield launches, stops
        finally:
            worker_module.subprocess, worker_module.stop_worker = real_subprocess, real_stop

    def test_only_a_literal_true_completion_runs_the_checks(self):
        def runs(report):
            return self.workers.has_stage_checks(self.spec(), report)

        self.assertIs(runs(json.dumps({"complete": True})), True)
        for report in ('{"complete": false}', '{"complete": "false"}', '{"complete": "no"}',
                       '{"complete": "true"}', '{"complete": 1}', '{"complete": 0}',
                       '{"complete": null}', '{}', None, "not an answer at all"):
            self.assertIs(runs(report), False, report)

    def test_an_existing_stop_request_launches_no_check(self):
        stopped = threading.Event()
        stopped.set()
        with self.recorded_launches(lambda: None) as (launches, stops):
            with self.assertRaisesRegex(ProviderError, "Stopped by the manager"):
                self.workers.run_checks(self.spec(("first", "second")), self.call_dir(), stopped)
            self.assertEqual(launches, [])
            self.assertEqual(stops, [])
        self.assertFalse((self.call_dir() / "checks.log").exists())

    def test_a_stop_between_checks_launches_no_further_check(self):
        stopped = threading.Event()
        with self.recorded_launches(stopped.set) as (launches, stops):
            with self.assertRaisesRegex(ProviderError, "Stopped by the manager"):
                self.workers.run_checks(self.spec(("first", "second")), self.call_dir(), stopped)
            self.assertEqual(launches, ["first"])
        log = (self.call_dir() / "checks.log").read_text()
        self.assertIn("$ first", log)
        self.assertNotIn("$ second", log)


class ShowDigestTests(FolderTestCase):
    """`worker show`'s digest (Task 2), rendered from recorded call files: no
    sandbox-exec or ps is needed, so unlike WorkerCallTests this class also
    runs inside the worker boundary; the end-to-end digest tests of
    WorkerCallTests and IntegratedWorkerTests still run on the outer host."""

    BASE, AFTER = "b" * 40, "c" * 40

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager").save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def record(self, call_id, *, role=None, checks=None, state="finished", report=None, folder=None, **fields):
        """A call record as the detached runner leaves it after Task 1: the
        stage, the report and the harness checks the digest renders."""
        stage = {**STAGE}
        if role:
            stage["role"] = role
        if checks is not None:
            stage["checks"] = checks
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(folder or self.repo), "stage": stage, "tools": ["read", "bash"],
             "writable_paths": [], "cwd": str(folder or self.repo), "base": self.BASE, "created_at": time.time()}))
        self.workers.write_status(call_dir, state=state, created_at=time.time(),
                                  report=None if report is None else json.dumps(report), **fields)
        return call_id

    def cli(self, *argv):
        """Run one harness CLI command against this profile, like test_cli_round_trip."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(["--home", str(self.home), *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def harness_checks(self):
        return [{"command": "true", "exit_code": 0, "passed": True, "timed_out": False,
                 "seconds": 0.01, "tail": ""},
                {"command": "cat missing.txt", "exit_code": 1, "passed": False, "timed_out": False,
                 "seconds": 0.02, "tail": "cat: missing.txt: No such file or directory"},
                {"command": "sleep 10", "exit_code": None, "passed": False, "timed_out": True,
                 "seconds": 1.0, "tail": ""}]

    def worker_report(self):
        return {"summary": "Created greeting", "complete": True, "status": "done", "risks": "none",
                "questions": ["Where is the spec?"],
                "checks": [{"command": "cat greeting.txt", "passed": True, "evidence": "hello"},
                           {"command": "cat missing.txt", "passed": False, "evidence": "no file"}]}

    def test_finish_records_and_shows_files_outside_touches(self):
        ident = "112233445566"
        self.workers.cfg.scratch_dir = str(self.root / "scratch")
        folder = Folder(self.repo)
        base = folder.snapshot(None, "base", self.root / "scratch")
        (self.repo / "allowed.txt").write_text("allowed")
        (self.repo / "other.txt").write_text("other")
        self.record(ident)
        call_dir = self.workers.call_dir(ident)
        spec = json.loads((call_dir / "call.json").read_text())
        spec["base"] = base
        spec["stage"]["touches"] = ["allowed.txt"]
        (call_dir / "call.json").write_text(json.dumps(spec))
        status = self.workers.finish(call_dir, spec, folder, None, None)
        self.assertEqual(status["outside_touches"], ["other.txt"])
        self.assertIn("other.txt", self.workers.show(ident))

    def test_stage_keeps_touch_and_dependency_lists(self):
        stage = check_stage({**STAGE, "touches": ["src/**"], "after": ["first"]})
        self.assertEqual(stage["touches"], ["src/**"])
        self.assertEqual(stage["after"], ["first"])

    def test_touch_globs_must_be_relative_and_do_not_escape(self):
        for pattern in ("/absolute/**", "../outside", "src/../escape", "src\\file"):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                check_stage({**STAGE, "touches": [pattern]})

    def test_double_star_covers_nested_changes(self):
        ident = "112233445566"
        self.workers.cfg.scratch_dir = str(self.root / "scratch")
        folder = Folder(self.repo)
        base = folder.snapshot(None, "base", self.root / "scratch")
        (self.repo / "src" / "nested").mkdir(parents=True)
        (self.repo / "src" / "nested" / "in.py").write_text("x")
        self.record(ident)
        call_dir = self.workers.call_dir(ident)
        spec = json.loads((call_dir / "call.json").read_text())
        spec["base"] = base
        spec["stage"]["touches"] = ["src/**"]
        status = self.workers.finish(call_dir, spec, folder, None, None)
        self.assertEqual(status["outside_touches"], [])

    def test_show_is_a_digest(self):
        self.record("112233445566", checks=["true", "cat missing.txt"], report=self.worker_report(),
                    harness_checks=self.harness_checks(), checks_passed=False, after=self.AFTER,
                    changed=" 1 file changed, 1 insertion(+)")
        text = self.workers.show("112233445566")
        self.assertIn("PASS true (exit 0, 0.01s)", text)
        self.assertIn("FAIL cat missing.txt (exit 1, 0.02s)", text)
        self.assertIn("    cat: missing.txt: No such file or directory", text)  # the failure's tail, indented
        self.assertIn("TIMEOUT sleep 10 (timeout, 1.0s)", text)
        self.assertIn("Created greeting", text)
        self.assertIn("status: done", text)
        self.assertIn("risks: none", text)
        self.assertIn("question: Where is the spec?", text)
        self.assertIn("worker-claimed checks: 2 (1 passed)", text)
        self.assertNotIn('"evidence":', text)      # no raw report JSON
        self.assertNotIn("diff --git", text)       # no diff without --diff
        self.assertIn(f"one file's diff: git -C {self.repo} diff {self.BASE} {self.AFTER} -- PATH", text)
        self.assertIn(" diff ", text.split("one file's diff:")[1])
        # the digest sections appear in the planned order
        order = [text.index("changed files:"), text.index("checks run by the harness:"),
                 text.index("worker report:"), text.index("one file's diff:")]
        self.assertEqual(order, sorted(order))

    def test_show_without_checks_has_no_checks_section(self):
        self.record("112233445566", report=self.worker_report(), after=self.AFTER)
        text = self.workers.show("112233445566")
        self.assertNotIn("checks run by the harness:", text)
        self.assertIn("worker report:", text)

    def test_show_reviewer_verdicts_and_findings(self):
        report = {**self.worker_report(), "role": "task_review", "spec_verdict": "fail",
                  "quality_verdict": "pass", "reviewed_base": "d" * 40, "reviewed_head": "e" * 40,
                  "findings": [{"severity": "important", "file": "agent_harness/x.py",
                                "evidence": "x is wrong here", "recommendation": "fix x"},
                               {"severity": "minor", "file": "tests/test_x.py", "evidence": "e" * 500,
                                "recommendation": "FIX_HANDLER"},
                               {"severity": "minor", "file": "d" * 200, "evidence": "y" * 500,
                                "recommendation": "FIX_LONG_PATH"}]}
        self.record("210987654321", role="task_review", report=report)
        text = self.workers.show("210987654321")
        self.assertIn("spec: fail", text)
        self.assertIn("quality: pass", text)
        self.assertIn(f"reviewed range: {'d' * 40}..{'e' * 40}", text)
        self.assertIn("[important] agent_harness/x.py: x is wrong here -> fix x", text)
        # harness_issues/013: a long finding keeps its marker, a readable
        # share of the evidence and the whole recommendation inside 300
        # characters, indentation included — and so does a long file path.
        long_lines = [line for line in text.splitlines() if line.lstrip().startswith("[minor]")]
        self.assertEqual(len(long_lines), 2)
        for line, fix in zip(long_lines, ("FIX_HANDLER", "FIX_LONG_PATH")):
            self.assertIn(" -> ", line)
            self.assertTrue(line.rstrip().endswith(fix))
            self.assertGreater(line.index(" -> "), 20)  # evidence stays readable
            self.assertLessEqual(len(line), 300)

    def test_show_without_a_report(self):
        self.record("210987654321", state="stopped")
        text = self.workers.show("210987654321")
        self.assertIn("worker report:", text)
        self.assertIn("(no report)", text)

    def test_show_with_an_unparseable_report(self):
        self.record("210987654321", report=self.worker_report())
        self.workers.write_status(self.store.root / "calls" / "210987654321", report="the worker wrote prose")
        text = self.workers.show("210987654321")
        self.assertIn("worker report:", text)
        self.assertIn("not valid JSON", text)
        self.assertNotIn('"evidence":', text)

    def test_show_with_malformed_legacy_questions(self):
        # harness_issues/013: legacy reports reach the digest without the
        # role-schema gate, so a non-list questions value must not crash
        # show() or `worker wait --show`; --json keeps the raw report.
        self.record("112233445566", report={"summary": "legacy", "questions": 123}, after=self.AFTER)
        text = self.workers.show("112233445566")
        self.assertIn("summary: legacy", text)
        self.assertNotIn("question:", text)
        code, out = self.cli("worker", "wait", "112233445566", "--timeout", "5", "--show")
        self.assertEqual(code, 0)
        self.assertIn("summary: legacy", out)
        code, out = self.cli("worker", "show", "112233445566", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["report"], '{"summary": "legacy", "questions": 123}')

    def test_diff_hint_quotes_a_path_with_spaces(self):
        # harness_issues/013: a supported repository path containing a space
        # must survive the copy-pasteable one-file diff hint; PATH stays the
        # literal placeholder.
        spaced = "/private/tmp/Application Support/repo"
        self.record("112233445566", folder=spaced, report=self.worker_report(), after=self.AFTER)
        text = self.workers.show("112233445566")
        hint = text.split("one file's diff:")[1].strip()
        args = shlex.split(hint)
        self.assertEqual(args[:3], ["git", "-C", spaced])
        self.assertEqual(args[-1], "PATH")

    def test_wait_multiple_returns_ended_call_and_shows_its_digest(self):
        self.record("111111111111", state="running")
        self.record("222222222222", report=self.worker_report(), after=self.AFTER)
        old = Path.cwd()
        try:
            os.chdir(self.root)
            code, out = self.cli("worker", "wait", "111111111111", "222222222222", "--timeout", "0")
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["call_id"], "222222222222")
            code, out = self.cli("worker", "wait", "111111111111", "222222222222", "--timeout", "0", "--show")
            self.assertEqual(code, 0)
            self.assertIn("222222222222", out)
            self.record("333333333333", state="running")
            code, out = self.cli("worker", "wait", "111111111111", "333333333333", "--timeout", "0")
            self.assertEqual(code, 2)
        finally:
            os.chdir(old)

    def test_wait_show_prints_digest_when_ended(self):
        self.record("0123456789ab", checks=["true"], report=self.worker_report(),
                    harness_checks=self.harness_checks()[:1], checks_passed=True, after=self.AFTER)
        code, out = self.cli("worker", "wait", "0123456789ab", "--timeout", "30", "--show")
        self.assertEqual(code, 0)
        self.assertIn("checks run by the harness:", out)
        self.assertIn("PASS true", out)
        self.assertNotIn('"call_id"', out)  # the digest, not the JSON summary
        # While the call is running, --show changes nothing: JSON and exit 2.
        self.record("fedcba987654", state="running")
        code, out = self.cli("worker", "wait", "fedcba987654", "--timeout", "0", "--show")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["state"], "running")


class ExecutionEvidenceTests(FolderTestCase):
    """Recovery Task 2: the controller-run check evidence a review package
    carries, built from recorded call files and real snapshots — no
    sandbox-exec or ps is needed, so unlike WorkerCallTests this class also
    runs inside the worker boundary."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        self.folder = Folder(self.repo)
        self.scratch = self.root / "scratch"

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def snapshot(self, name, files):
        for path, content in files.items():
            (self.repo / path).write_text(content)
        return self.folder.snapshot(None, name, self.scratch)

    def record(self, call_id, created_at, *, role="implement", provenance=None,
               harness_checks=None, checks_passed=None, folder=None, directory=None):
        """A finished call record as the detached runner leaves it under
        Task 2: results, verdict and the check provenance it recorded.
        `directory` writes the record under a different call directory name,
        for tests of the call-id/path tie-break."""
        folder = str(folder or self.repo)
        call_dir = self.store.root / "calls" / (directory or call_id)
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": folder, "repository": folder,
             "stage": {"title": "t", "task": "x", "acceptance": "y", "role": role},
             "tools": ["read"], "writable_paths": [], "cwd": folder,
             "base": "b" * 40, "created_at": created_at}))
        status = {"state": "finished", "created_at": created_at}
        if harness_checks is not None:
            status.update(harness_checks=harness_checks, checks_passed=checks_passed)
        if provenance is not None:
            status["check_provenance"] = provenance
        self.workers.write_status(call_dir, **status)
        return call_dir

    def test_entries_preserve_results_and_label_the_truth(self):
        older = self.snapshot("older", {"greeting.txt": "hello\n"})   # the earlier call's tree
        head = self.snapshot("head", {"greeting.txt": "hello\n", "second.txt": "two\n"})
        exact = [{"command": "pytest -q", "exit_code": 0, "passed": True, "timed_out": False,
                  "seconds": 1.25, "tail": "3 passed"},
                 {"command": "cat missing.txt", "exit_code": 1, "passed": False, "timed_out": False,
                  "seconds": 0.01, "tail": "cat: missing.txt: No such file or directory"},
                 {"command": "sleep 10", "exit_code": None, "passed": False, "timed_out": True,
                  "seconds": 2.0, "tail": ""}]
        self.record("aaaaaaaaaaaa", 100.0, harness_checks=exact, checks_passed=False,
                    provenance={"before": head, "after": head, "cwd": str(self.repo),
                                "tree": self.folder.tree(head), "source_unchanged": True})
        self.record("bbbbbbbbbbbb", 200.0, harness_checks=exact[:1], checks_passed=True)  # no provenance
        self.record("cccccccccccc", 300.0, harness_checks=exact[:1], checks_passed=True,
                    provenance={"before": older, "after": head, "cwd": str(self.repo),
                                "tree": None, "source_unchanged": False})
        self.record("dddddddddddd", 400.0, harness_checks=exact[:1], checks_passed=True,
                    provenance={"before": older, "after": older, "cwd": str(self.repo),
                                "tree": self.folder.tree(older), "source_unchanged": True})
        evidence = self.workers.execution_evidence(
            self.repo, head, ["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc", "dddddddddddd"])
        self.assertEqual([entry["applicability"] for entry in evidence],
                         ["current", "unknown", "invalidated", "historical"])
        self.assertEqual([entry["applies_to_review_head"] for entry in evidence],
                         [True, False, False, False])
        # exact preservation: exit codes, timeouts and tails survive verbatim
        self.assertEqual(evidence[0]["harness_checks"], exact)
        self.assertIs(evidence[0]["checks_passed"], False)   # a failed check stays failed
        self.assertEqual(evidence[0]["check_provenance"]["cwd"], str(self.repo))
        self.assertIsNone(evidence[1]["check_provenance"])   # missing provenance stays unknown
        # unknown call ids are skipped, never invented
        self.assertEqual(self.workers.execution_evidence(self.repo, head, ["eeeeeeeeeeee"]), [])

    def test_the_ocr_review_path_carries_the_same_execution_provenance(self):
        # Task 8b: the OCR backend builds the evidence package exactly as the
        # Pi reviewer's, so the controller-run checks keep their per-call
        # provenance and applicability — and the OCR review record itself is a
        # review call, never implementation evidence for a later review.
        from test_ocr_reviewer import install_fake_ocr
        base = self.snapshot("ocrbase", {"greeting.txt": "hello\n"})
        head = self.snapshot("ocrhead", {"greeting.txt": "hello there\n"})
        checks = [{"command": "cat greeting.txt", "exit_code": 0, "passed": True,
                   "timed_out": False, "seconds": 0.1, "tail": "hello there"}]
        call_dir = self.store.root / "calls" / "aaaaaaaaaaaa"
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": "aaaaaaaaaaaa", "folder": str(self.repo), "repository": str(self.repo),
             "stage": {"title": "t", "task": "x", "acceptance": "y", "role": "implement"},
             "tools": ["read"], "writable_paths": [], "cwd": str(self.repo),
             "integrations": {"role": "implement", "skills": []},
             "base": base, "created_at": 100.0}))
        self.workers.write_status(call_dir, state="finished", created_at=100.0,
                                  finished_at=101.0, after=head,
                                  report='{"summary": "done", "complete": true, "status": '
                                         '"done", "checks": [], "risks": "none"}',
                                  harness_checks=checks, checks_passed=True,
                                  check_provenance={"before": head, "after": head,
                                                    "cwd": str(self.repo),
                                                    "tree": self.folder.tree(head),
                                                    "source_unchanged": True})
        self.workers.cfg.review_backend = "ocr"
        self.workers.cfg.ocr_bin = str(install_fake_ocr(self.root / "bin-ocr",
                                                        preview=["greeting.txt"]))
        specification = self.root / "approved.md"
        specification.write_text("Approved specification.\n")
        result = self.workers.review("aaaaaaaaaaaa", specification)
        self.assertEqual(result["status"], "reviewed", result.get("failure"))
        package = json.loads(Path(result["evidence_package"]).read_text())
        entry = package["execution_evidence"][0]
        self.assertEqual(entry["call_id"], "aaaaaaaaaaaa")
        self.assertEqual(entry["applicability"], "current")
        self.assertTrue(entry["applies_to_review_head"])
        self.assertEqual(entry["harness_checks"], checks)
        # the OCR review record is a review-role call: excluded from a later
        # review's implementation evidence window like any reviewer call
        _, spec, _ = self.workers.read(result["review_id"])
        self.assertEqual(spec["stage"]["role"], "task_review")
        self.record("000000000009", 150.0, role="task_review")
        _, first, _ = self.workers.read("aaaaaaaaaaaa")
        _, source, _ = self.workers.read("000000000009")
        self.assertEqual(self.workers.reviewed_call_ids(source, first), ["aaaaaaaaaaaa"])

    def test_reviewed_call_ids_span_the_reviewed_range_only(self):
        for call_id, created, role, folder in (("000000000001", 100.0, "implement", None),
                                               ("000000000002", 200.0, "implement", None),
                                               ("000000000003", 250.0, "task_review", None),
                                               ("000000000006", 220.0, "implement", self.outside),
                                               ("000000000004", 300.0, "implement", None),
                                               ("000000000005", 400.0, "implement", None)):
            self.record(call_id, created, role=role, folder=folder)
        _, first, _ = self.workers.read("000000000002")
        _, source, _ = self.workers.read("000000000004")
        self.assertEqual(self.workers.reviewed_call_ids(source, first),
                         ["000000000002", "000000000004"])
        self.assertEqual(self.workers.reviewed_call_ids(source, source), ["000000000004"])

    def test_reviewed_call_ids_are_chronological_not_uuid_path_sorted(self):
        # The full-suite flake: random UUID directory names landed inverse to
        # created_at, and path sorting returned newest-first evidence.
        for call_id, created, role, folder in (("eeeeeeeeeeee", 100.0, "implement", None),
                                               ("bbbbbbbbbbbb", 180.0, "implement", None),
                                               ("dddddddddddd", 200.0, "task_review", None),
                                               ("999999999999", 220.0, "implement", self.outside),
                                               ("aaaaaaaaaaaa", 250.0, "implement", None)):
            self.record(call_id, created, role=role, folder=folder)
        _, first, _ = self.workers.read("eeeeeeeeeeee")
        _, source, _ = self.workers.read("aaaaaaaaaaaa")
        # oldest first regardless of UUID path order, with the reviewer-role,
        # other-folder and out-of-window filters still applied
        self.assertEqual(self.workers.reviewed_call_ids(source, first),
                         ["eeeeeeeeeeee", "bbbbbbbbbbbb", "aaaaaaaaaaaa"])
        # a source record without a timestamp still falls back to itself alone
        self.assertEqual(self.workers.reviewed_call_ids({"call_id": "aaaaaaaaaaaa"}, first),
                         ["aaaaaaaaaaaa"])

    def test_reviewed_call_ids_break_equal_time_ties_on_call_id_then_path(self):
        # Equal created_at must stay deterministic: call id decides before the
        # directory name, so the order never depends on glob iteration.
        self.record("000000000005", 100.0)
        self.record("cccccccccccc", 150.0, directory="111111111111")
        self.record("bbbbbbbbbbbb", 150.0, directory="999999999999")
        self.record("000000000008", 200.0)
        _, first, _ = self.workers.read("000000000005")
        _, source, _ = self.workers.read("000000000008")
        self.assertEqual(self.workers.reviewed_call_ids(source, first),
                         ["000000000005", "bbbbbbbbbbbb", "cccccccccccc", "000000000008"])

    def test_check_provenance_only_proves_an_unchanged_source(self):
        spec = {"call_id": "aaaaaaaaaaaa", "folder": str(self.repo), "cwd": str(self.repo)}
        head = git(self.repo, "rev-parse", "HEAD")
        before = self.workers.check_source_snapshot(spec, "before")
        provenance = self.workers.check_source_provenance(spec, before)
        self.assertEqual(sorted(provenance), ["after", "before", "cwd", "source_unchanged", "tree"])
        self.assertTrue(provenance["source_unchanged"])
        self.assertEqual(provenance["tree"], self.folder.tree(provenance["after"]))
        self.assertEqual(provenance["before"], before)
        self.assertEqual(provenance["cwd"], str(self.repo))
        # the provenance snapshots never move the user's HEAD, branch or index
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        # a check batch that writes cannot prove the resulting tree
        before = self.workers.check_source_snapshot(spec, "before")
        (self.repo / "check-output.txt").write_text("written by a check\n")
        changed = self.workers.check_source_provenance(spec, before)
        self.assertFalse(changed["source_unchanged"])
        self.assertIsNone(changed["tree"])
        # a snapshot that cannot be taken leaves the batch unknown
        self.assertIsNone(self.workers.check_source_snapshot(
            {"call_id": "bbbbbbbbbbbb", "folder": str(self.outside)}, "before"))
        self.assertIsNone(self.workers.check_source_provenance(spec, None))


class WorkerChecksTests(FolderTestCase):
    """The harness's own stage-check runner in process, with the Seatbelt
    launcher shimmed off: these pin run_checks' read-back and offset mechanics
    (harness_issues/009 and 010), which are independent of the sandbox itself.
    The confined end-to-end behavior stays covered by the outer-host
    WorkerCallTests; the shim still generates the real profile bytes, it only
    skips applying them."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        shim = self.root / "bin"
        shim.mkdir()
        self.seatbelt = shim / "seatbelt-shim"
        # Drop sandbox-exec's `-f <profile>` arguments and run the command.
        self.seatbelt.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
        self.seatbelt.chmod(0o755)
        (self.root / "scratch" / "aaaaaaaaaaaa").mkdir(parents=True, exist_ok=True)
        self.store = Store(self.home / ".runtime")
        Config(profile="manager", pi_bin=str(shim / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.call_dir = self.workers.calls / "aaaaaaaaaaaa"
        self.call_dir.mkdir(parents=True)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def run_checks(self, checks):
        """run_checks on a minimal implementer spec, sandbox-exec shimmed."""
        spec = {"call_id": "aaaaaaaaaaaa", "folder": str(self.repo), "repository": str(self.repo),
                "cwd": str(self.repo), "stage": {**STAGE, "checks": checks},
                "tools": [], "requires": [], "writable_paths": []}
        with mock.patch.object(worker_module, "SANDBOX_EXEC", str(self.seatbelt)):
            return self.workers.run_checks(spec, self.call_dir, threading.Event())

    def test_huge_check_output_is_read_back_bounded(self):
        # harness_issues/009: however long a check's output is, the runner
        # reads back only the bounded end check_tail can keep — never the
        # whole segment at once. The spy counts every byte read from
        # checks.log; the log itself keeps everything the check wrote.
        real_open = builtins.open
        reads = []

        class SpiedHandle:
            def __init__(self, handle):
                self.handle = handle

            def seek(self, offset):
                return self.handle.seek(offset)

            def fileno(self):
                return self.handle.fileno()

            def read(self, size=-1):
                data = self.handle.read(size)
                reads.append(len(data))
                return data

            def close(self):
                return self.handle.close()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        def spying_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if "b" in mode and "r" in mode and Path(file).name == "checks.log":
                return SpiedHandle(handle)
            return handle

        with mock.patch.object(builtins, "open", spying_open):
            results = self.run_checks(["yes | head -c 3000000"])
        self.assertGreater((self.call_dir / "checks.log").stat().st_size, 2_000_000)
        self.assertEqual(results[0]["exit_code"], 0)
        self.assertLessEqual(len(results[0]["tail"]), 4000)
        self.assertTrue(reads)
        self.assertLessEqual(max(reads), 32768)
        # Q5a correction: check_tail's cap is 4000 *characters*, and a UTF-8
        # character spans up to 4 bytes, so the bound must hold a full tail of
        # four-byte characters intact — 8192 bytes could not.
        emoji = self.run_checks(['python3 -c \'print("\\U0001F600" * 4000)\''])
        self.assertEqual(emoji[0]["tail"], "\U0001F600" * 4000)

    def test_each_checks_tail_starts_at_its_own_segment(self):
        # harness_issues/010: a segment's offset must be a real byte offset,
        # never a text-mode tell() cookie. CPython's cookie happens to equal
        # the byte position, so this simulates an implementation where it does
        # not — the patched text handle reports characters, not bytes — and
        # each check's tail must still start exactly at its own output.
        real_open = io.open

        class CookieHandle:
            """A text handle whose tell() cookie is not a byte offset."""

            def __init__(self, handle):
                self.handle, self.chars = handle, 0

            def write(self, text):
                self.chars += len(text)
                return self.handle.write(text)

            def flush(self):
                return self.handle.flush()

            def tell(self):
                return self.chars

            def fileno(self):
                return self.handle.fileno()

            def close(self):
                return self.handle.close()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        def cookie_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            if "b" not in mode and Path(file).name == "checks.log":
                return CookieHandle(handle)
            return handle

        with mock.patch.object(io, "open", cookie_open):
            results = self.run_checks(["printf 'first-output\\n'",
                                       "printf 'second-output\\n' # " + "é" * 40])
        self.assertEqual(results[0]["tail"], "first-output")
        self.assertEqual(results[1]["tail"], "second-output")


class ParallelWorktreeTests(FolderTestCase):
    def test_grouped_review_uses_task_worktree_and_profile_mode(self):
        from test_fix_loop import passing
        self.cfg.integration_mode = "superpowers"
        specification = self.root / "approved.md"
        specification.write_text("Approved task specification.\n")
        loops = FixLoops(self.workers)
        real_popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=4242)
            return real_popen(command, *args, **kwargs)
        def integration(folder, repository, role, skills, tools, grants, runtime):
            return {"role": role, "tools": tools, "memory_dir": None, "skills": []}
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch), \
             mock.patch.object(self.workers.integrations, "prepare", side_effect=integration), \
             mock.patch.object(loops, "_spawn_driver", return_value=None):
            started = loops.start(self.repo, STAGE, group="batch", task="one", review_spec=specification)
            self.assertEqual(started["status"], "started", started)
            call_dir, call, _ = self.workers.read(started["call_id"])
            self.assertEqual(call["integration_mode"], "superpowers")
            tree = Folder(call["folder"])
            (tree.root / "result.txt").write_text("from task worktree\n")
            after = tree.snapshot(f"refs/agent-manager/{started['call_id']}/after", "after",
                                  self.workers.scratch(started["call_id"]))
            self.workers.write_status(call_dir, state="finished", after=after, checks_passed=True,
                                      report=json.dumps({"summary": "done", "complete": True, "checks": [],
                                                         "status": "done", "risks": "none"}))
            implementation = self.workers.status(started["call_id"])
            with mock.patch.object(loops, "_await", side_effect=[implementation, passing()]):
                result = loops.drive(started["loop_id"])
        self.assertEqual(result["state"], "passed", result)
        review_id = result["rounds"][0]["review_call"]
        _, review, _ = self.workers.read(review_id)
        self.assertEqual(review["folder"], call["folder"])
        self.assertEqual(review["integrations"]["role"], "task_review")
        self.assertEqual((Path(review["cwd"]) / "result.txt").read_text(), "from task worktree\n")
        package = json.loads(next((self.store.root / "review-packages" / "interactive").glob("*.json")).read_text())
        self.assertEqual(package["approved_spec"]["text"], "Approved task specification.\n")

    def test_grouped_legacy_review_spec_is_refused_before_worktree_setup(self):
        self.cfg.integration_mode = "superpowers"
        specification = self.root / "approved.md"
        specification.write_text("Approved task specification.\n")
        loops = FixLoops(self.workers)
        with mock.patch.object(worker_module.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(ValueError, "integrated"):
                loops.start(self.repo, STAGE, group="batch", task="one", mode="legacy",
                            review_spec=specification)
        launch.assert_not_called()
        self.assertFalse(Path(self.cfg.worktrees_dir).exists())

    def test_skipped_task_review_is_recorded_as_skipped(self):
        self.cfg.integration_mode = "superpowers"
        specification = self.root / "approved.md"
        specification.write_text("Approved task specification.\n")
        loops = FixLoops(self.workers)
        real_popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=4242)
            return real_popen(command, *args, **kwargs)
        def integration(folder, repository, role, skills, tools, grants, runtime):
            return {"role": role, "tools": tools, "memory_dir": None, "skills": []}
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch), \
             mock.patch.object(self.workers.integrations, "prepare", side_effect=integration), \
             mock.patch.object(loops, "_spawn_driver", return_value=None):
            started = loops.start(self.repo, {**STAGE, "checks": ["true"]}, group="batch", task="one",
                                  review_spec=specification, task_review=False)
        self.assertEqual(started["status"], "started", started)
        self.assertIsNone(loops.load(started["loop_id"])["review_spec"])
        event = self.store.db.execute("SELECT data FROM events WHERE kind='loop_started'").fetchone()
        self.assertFalse(json.loads(event[0])["review"])

    def test_two_worktrees_share_graph_artifact_with_separate_bindings(self):
        from concurrent.futures import ThreadPoolExecutor
        import test_graph_query as graph_fixture
        from agent_harness.graph import GraphStore, GraphifySettings
        (self.repo / "source.py").write_text("value = 1\n")
        git(self.repo, "add", "source.py")
        git(self.repo, "commit", "-qm", "source")
        real_popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=4242)
            return real_popen(command, *args, **kwargs)
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch):
            calls = [self.workers.start(self.repo, STAGE, group="batch", task=task)
                     for task in ("one", "two")]
        def builder(source, output):
            built = graph_fixture.fake_graph(source)
            out = Path(output) / "graphify-out"
            out.mkdir(parents=True, exist_ok=True)
            (out / "graph.json").write_text(json.dumps(built))
            return graph_fixture.summary_of(built, out)
        graphs = GraphStore(self.store.root, GraphifySettings(enabled=True),
                            toolchain=dict(graph_fixture.FAKE_TOOLCHAIN), builder=builder)
        def prepare(call):
            result = graphs.prepare(Folder(call["folder"]), snapshot=call["base"], locked=True)
            self.assertEqual(result["status"], "ready", result)
            return result, graphs.write_binding(result)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(prepare, calls))
        self.assertEqual(results[0][0]["graph_id"], results[1][0]["graph_id"])
        self.assertNotEqual(results[0][1], results[1][1])
        for call, (_, binding) in zip(calls, results):
            self.assertEqual(json.loads(binding.read_text())["worktree"]["root"], call["folder"])

    def test_parallel_controllers_keep_store_events(self):
        from concurrent.futures import ThreadPoolExecutor
        barrier = threading.Barrier(2)
        def write_events(task):
            store = Store(self.store.root)
            try:
                barrier.wait(5)
                for number in range(10):
                    store.event("parallel_task", task=task, number=number)
            finally:
                store.db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(write_events, task) for task in ("one", "two")]
            for future in futures:
                future.result(timeout=20)
        lines = [json.loads(line) for line in (self.store.root / "events.jsonl").read_text().splitlines()]
        events = [line for line in lines if line["kind"] == "parallel_task"]
        self.assertEqual(len(events), 20)
        self.assertEqual(len({line["id"] for line in events}), 20)
        self.assertEqual({line["data"]["task"] for line in events}, {"one", "two"})

    def test_grouped_loop_keeps_first_call_in_task_worktree(self):
        real_popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=4242)
            return real_popen(command, *args, **kwargs)
        loops = FixLoops(self.workers)
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch):
            result = loops.start(self.repo, {**STAGE, "checks": ["true"]}, group="batch", task="one",
                                 rounds=1, task_review=False)
        self.assertEqual(result["status"], "started")
        call = self.workers.read(result["call_id"])[1]
        loop = loops.load(result["loop_id"])
        self.assertEqual(loop["folder"], call["folder"])
        self.assertTrue(Path(call["folder"]).is_relative_to(Path(self.cfg.worktrees_dir)))
        self.assertEqual(call["stage"]["checks"], ["true"])

    def test_graph_binding_publication_handles_concurrent_threads(self):
        from concurrent.futures import ThreadPoolExecutor
        from agent_harness import graph
        graphs = graph.GraphStore(self.store.root, graph.GraphifySettings(enabled=True))
        barrier = threading.Barrier(2)
        def publish():
            barrier.wait(5)
            return graphs.write_binding({})
        document = {"binding_id": "same", "graph_id": "graph"}
        with mock.patch.object(graph, "build_binding", return_value=document), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(publish) for _ in range(2)]
            paths = [future.result(timeout=10) for future in futures]
        self.assertEqual(paths[0], paths[1])
        self.assertEqual(json.loads(paths[0].read_text()), document)

    def test_graph_binding_waits_for_shared_artifact_lock(self):
        from agent_harness import graph
        graphs = graph.GraphStore(self.store.root, graph.GraphifySettings(enabled=True))
        finished = threading.Event()
        errors = []
        def publish():
            try:
                graphs.write_binding({})
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()
        with mock.patch.object(graph, "build_binding", return_value={"binding_id": "same", "graph_id": "graph"}):
            with graphs._artifact_lock("graph"):
                thread = threading.Thread(target=publish)
                thread.start()
                self.assertFalse(finished.wait(0.2))
            thread.join(5)
        self.assertTrue(finished.is_set())
        self.assertEqual(errors, [])

    def test_two_group_calls_keep_independent_locks_snapshots_and_scratch(self):
        held = []
        real_popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                held.append(os.dup(kwargs["pass_fds"][0]))
                return types.SimpleNamespace(pid=4242)
            return real_popen(command, *args, **kwargs)
        try:
            with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch):
                first = self.workers.start(self.repo, STAGE, group="batch", task="one")
                second = self.workers.start(self.repo, STAGE, group="batch", task="two")
                busy = self.workers.start(self.repo, STAGE, group="batch", task="one")
            self.assertEqual([first["status"], second["status"], busy["status"]],
                             ["started", "started", "folder_busy"])
            self.assertNotEqual(first["folder"], second["folder"])
            for result, text in ((first, "one"), (second, "two")):
                ident = result["call_id"]
                tree = Folder(result["folder"])
                (tree.root / "result.txt").write_text(text)
                tree.snapshot(f"refs/agent-manager/{ident}/after", "after", self.workers.scratch(ident))
                self.assertEqual(git(tree.root, "show", f"refs/agent-manager/{ident}/after:result.txt"), text)
                self.assertTrue((self.workers.calls / ident / "call.json").exists())
            self.assertNotEqual(self.workers.scratch(first["call_id"]), self.workers.scratch(second["call_id"]))
        finally:
            for fd in held:
                os.close(fd)

    def test_setup_creates_group_working_directory(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        def setup(spec, call_dir, stopped):
            (Path(spec["folder"]) / "generated").mkdir()
            return [{"command": "prepare", "passed": True}]
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(self.workers, "run_checks", side_effect=setup), \
             mock.patch.object(worker_module, "subprocess", fake):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one", cwd="generated")
        self.assertEqual(result["status"], "started")
        self.assertEqual(result["cwd"], str(Path(result["folder"]) / "generated"))

    def test_group_outside_cwd_is_refused_before_setup(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(self.workers, "run_checks") as setup, \
             mock.patch.object(worker_module, "subprocess", fake):
            with self.assertRaises(ValueError):
                self.workers.start(self.repo, STAGE, group="batch", task="one", cwd=str(self.outside),
                                   grants=[str(self.outside)])
            setup.assert_not_called()

    def test_setup_cwd_symlink_must_remain_within_the_write_boundary(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        def setup(spec, call_dir, stopped):
            (Path(spec["folder"]) / "generated").symlink_to(self.outside, target_is_directory=True)
            return [{"command": "prepare", "passed": True}]
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(self.workers, "run_checks", side_effect=setup), \
             mock.patch.object(worker_module, "subprocess", fake):
            with self.assertRaises(ValueError):
                self.workers.start(self.repo, STAGE, group="batch", task="one", cwd="generated")

    def test_setup_link_supplies_group_working_directory(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (self.repo / "linked").mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"link": ["linked"]}}))
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(worker_module, "subprocess", fake):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one", cwd="linked",
                                        grants=[str(self.repo / "linked")])
        self.assertEqual(result["cwd"], str((self.repo / "linked").resolve()))
    def test_setup_changes_are_in_call_base(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        def setup(spec, call_dir, stopped):
            (Path(spec["folder"]) / "prepared.txt").write_text("ready")
            return [{"command": "prepare", "passed": True}]
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(self.workers, "run_checks", side_effect=setup), \
             mock.patch.object(worker_module, "subprocess", fake):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
        self.assertEqual(git(result["folder"], "show", result["base"] + ":prepared.txt"), "ready")
    def test_unavailable_graph_does_not_prevent_group_setup(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        resolved = {"role": "implement", "tools": ["read"], "memory_dir": None,
                    "skills": [worker_module.HARNESS_SKILL]}
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(worker_module, "subprocess", fake), \
             mock.patch.object(self.workers.integrations, "prepare", return_value=resolved), \
             mock.patch.object(self.workers, "prepare_call_graph", return_value={"status": "unavailable", "reason": "offline"}), \
             mock.patch.object(self.workers, "run_checks", return_value=[{"command": "prepare", "passed": True}]) as run:
            result = self.workers.start(self.repo, STAGE, group="batch", task="one", mode="superpowers")
            self.assertEqual(result["status"], "started")
            self.assertTrue(any("offline" in warning for warning in result["warnings"]))
            run.assert_called_once()
    def test_rejected_start_never_runs_or_marks_setup(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        with mock.patch.object(self.workers, "run_checks", return_value=[{"command": "prepare", "passed": True}]) as run:
            with self.assertRaises(ValueError):
                self.workers.start(self.repo, STAGE, group="batch", task="one", tools=["not-a-tool"])
            run.assert_not_called()
        key = "worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":batch"
        record = self.store.meta(key)
        self.assertFalse(record["tasks"]["one"]["setup_done"])
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        self.store = Store(self.home / ".runtime")
        self.cfg = Config(scratch_dir=str(self.root / "scratch"))
        self.cfg.worktrees_dir = str(self.root / "trees")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def group_fixture(self, changes):
        base = git(self.repo, "rev-parse", "HEAD")
        tasks = {}
        for name, content in changes:
            tree = self.root / ("task-" + name)
            git(self.repo, "worktree", "add", "--detach", str(tree), base)
            (tree / "README.md").write_text(content)
            snapshot = Folder(tree).snapshot(f"refs/agent-manager/{name}/after", name,
                                             self.root / ("scratch-" + name))
            tasks[name] = {"worktree": str(tree), "calls": [name], "setup_done": True}
        key = "worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":batch"
        self.store.set_meta(key, {"repository": str(self.repo), "base": base, "tasks": tasks})
        return key, base

    def interrupted_integration(self, interrupt_after):
        key, base = self.group_fixture([("one", "one\n"), ("two", "Test project\n")])
        task = self.root / "task-two"
        (task / "two.txt").write_text("two\n")
        Folder(task).snapshot("refs/agent-manager/two/after", "two", self.root / "scratch-two")
        (self.repo / "linked").mkdir()
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"link": ["linked"]}}))
        real_git = worker_module.run_git
        merges = 0

        def interrupt(cwd, *args, **kwargs):
            nonlocal merges
            result = real_git(cwd, *args, **kwargs)
            if args and args[0] == "merge":
                merges += 1
            if merges == 2 and ((interrupt_after == "merge" and args[0] == "merge") or
                                (interrupt_after == "advance" and args[:2] == ("reset", "--hard"))):
                progress = self.store.meta(key)["integration"]["in_progress"]
                self.assertEqual(progress["task"], "two")
                self.assertEqual(progress["candidate"],
                                 git(Path(cwd), "rev-parse", "HEAD") if interrupt_after == "advance" else None)
                (Path(cwd) / "interrupted.txt").write_text("partial\n")
                raise KeyboardInterrupt()
            return result

        def status(call):
            return {"state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}

        with mock.patch.object(self.workers, "status", side_effect=status):
            with mock.patch.object(worker_module, "run_git", side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.workers.integrate(self.repo, "batch")
            tree = Path(self.store.meta(key)["integration"]["worktree"])
            self.assertTrue((tree / "interrupted.txt").exists())
            try:
                result = self.workers.integrate(self.repo, "batch")
            except ValueError as exc:
                self.fail(f"Retry did not recover from interruption: {exc}")
        self.assertEqual(result["status"], "integrated")
        self.assertEqual(git(self.repo, "show", result["head"] + ":README.md"), "one")
        self.assertEqual(git(self.repo, "show", result["head"] + ":two.txt"), "two")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)
        self.assertTrue((tree / "linked").is_symlink())
        self.assertFalse((tree / "interrupted.txt").exists())

    def test_integration_recovers_when_interrupted_after_advancing_head(self):
        self.interrupted_integration("advance")

    def test_integration_recovers_when_interrupted_during_merge(self):
        self.interrupted_integration("merge")

    def test_interrupted_check_preserves_preexisting_untracked_file_it_staged(self):
        key, _ = self.group_fixture([("one", "one\n")])
        (self.repo / "linked").mkdir()
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": ["verify"], "setup": {"link": ["linked"]}}))
        def interrupt(spec, scratch, stopped):
            git(Path(spec["cwd"]), "add", "-f", "--", "linked")
            raise KeyboardInterrupt()
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            with mock.patch.object(self.workers, "run_checks", side_effect=interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.workers.integrate(self.repo, "batch")
            tree = Path(self.store.meta(key)["integration"]["worktree"])
            with mock.patch.object(self.workers, "run_checks", return_value=[{"command": "verify", "passed": True}]):
                self.assertEqual(self.workers.integrate(self.repo, "batch")["status"], "integrated")
        self.assertTrue((tree / "linked").is_symlink())

    def test_integration_conflict_reports_task_and_resumes_from_last_good(self):
        key, base = self.group_fixture([("one", "one\n"), ("two", "two\n")])
        def status(call):
            return {"state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}
        with mock.patch.object(self.workers, "status", side_effect=status):
            result = self.workers.integrate(self.repo, "batch")
            self.assertEqual(result["status"], "conflict")
            self.assertEqual(result["task"], "two")
            self.assertIn("README.md", result["files"])
            record = self.store.meta(key)
            self.assertEqual(list(record["integration"]["merged"]), ["one"])
            self.assertEqual(git(Path(record["integration"]["worktree"]), "rev-parse", "HEAD"),
                             record["integration"]["head"])
            tree = Path(record["tasks"]["two"]["worktree"])
            (tree / "README.md").write_text("Test project\n")
            (tree / "two.txt").write_text("two\n")
            Folder(tree).snapshot("refs/agent-manager/two/after", "two", self.root / "scratch-two")
            result = self.workers.integrate(self.repo, "batch")
            self.assertEqual(result["status"], "integrated")
            self.assertEqual(git(self.repo, "show", result["integrated"] + ":README.md"), "one")
            self.assertEqual(git(self.repo, "show", result["integrated"] + ":two.txt"), "two")
            self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)

    def test_delivery_refuses_dirty_tracked_files_and_preserves_head(self):
        key, base = self.group_fixture([("one", "one\n")])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        (self.repo / "README.md").write_text("user work\n")
        with self.assertRaisesRegex(ValueError, "README.md"):
            self.workers.deliver(self.repo, "batch")
        self.assertEqual((self.repo / "README.md").read_text(), "user work\n")
        (self.repo / "README.md").write_text("Test project\n")
        self.workers.deliver(self.repo, "batch")
        self.assertEqual((self.repo / "README.md").read_text(), "one\n")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), base)

    def test_integration_failed_check_identifies_task_and_keeps_last_good(self):
        key, _ = self.group_fixture([("one", "one\n"), ("two", "two\n")])
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": ["verify"]}))
        with mock.patch.object(self.workers, "status", side_effect=lambda call: {
                "state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}), \
             mock.patch.object(self.workers, "run_checks", return_value=[{"command": "verify", "passed": False}]):
            result = self.workers.integrate(self.repo, "batch")
        self.assertEqual((result["status"], result["task"]), ("checks_failed", "one"))
        integration = self.store.meta(key)["integration"]
        self.assertEqual(integration["merged"], {})
        self.assertEqual(git(Path(integration["worktree"]), "rev-parse", "HEAD"), integration["head"])

    def test_cleanup_group_only_after_abandon_and_dry_run(self):
        key, _ = self.group_fixture([("one", "one\n")])
        tree = Path(self.store.meta(key)["tasks"]["one"]["worktree"])
        with mock.patch.object(self.workers, "status", return_value={"state": "done"}):
            with self.assertRaisesRegex(ValueError, "delivered|abandoned"):
                self.workers.cleanup_group(self.repo, "batch")
            self.workers.abandon_group(self.repo, "batch")
            preview = self.workers.cleanup_group(self.repo, "batch", dry_run=True)
            self.assertIn(str(tree), preview["worktrees"])
            self.assertTrue(tree.exists())
            self.workers.cleanup_group(self.repo, "batch")
        self.assertFalse(tree.exists())

    def test_final_group_review_uses_base_to_integrated(self):
        key, base = self.group_fixture([("one", "one\n")])
        after = git(self.repo, "rev-parse", "refs/agent-manager/one/after")
        source = {"repository": str(self.repo), "folder": str(self.root / "task-one"),
                  "base": base, "stage": STAGE, "writable_paths": [],
                  "integrations": {"role": "implement", "skills": []}}
        spec = self.root / "approved.md"
        spec.write_text("Approved specification\n")
        with mock.patch.object(self.workers, "status", return_value={"state": "done", "after": after}), \
             mock.patch.object(self.workers, "read", return_value=(None, source, {})), \
             mock.patch.object(self.workers, "start", return_value={"status": "started"}), \
             mock.patch.object(self.workers, "execution_evidence", return_value=[]):
            integrated = self.workers.integrate(self.repo, "batch")
            result = self.workers.review_group(self.repo, "batch", spec)
        self.assertEqual(result["reviewed_base"], base)
        self.assertEqual(result["reviewed_head"], integrated["head"])
        package = json.loads(Path(result["evidence_package"]).read_text())
        self.assertIn("+one", package["diff"])

    def test_delivery_refuses_staged_change_even_if_worktree_matches_base(self):
        self.group_fixture([("one", "one\n")])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        (self.repo / "README.md").write_text("staged\n")
        git(self.repo, "add", "README.md")
        (self.repo / "README.md").write_text("Test project\n")
        with self.assertRaisesRegex(ValueError, "README.md"):
            self.workers.deliver(self.repo, "batch")
        self.assertEqual(git(self.repo, "show", ":README.md"), "staged")

    def test_delivery_refuses_new_file_ignored_after_integration(self):
        self.group_fixture([("one", "one\n")])
        tree = self.root / "task-one"
        (tree / "ignored.txt").write_text("generated\n")
        Folder(tree).snapshot("refs/agent-manager/one/after", "one", self.root / "scratch-one")
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        (self.repo / ".git" / "info" / "exclude").write_text("ignored.txt\n")
        (self.repo / "ignored.txt").write_text("user data\n")
        with self.assertRaisesRegex(ValueError, "ignored.txt"):
            self.workers.deliver(self.repo, "batch")
        self.assertEqual((self.repo / "ignored.txt").read_text(), "user data\n")

    def test_integration_supplies_project_setup_links_to_checks(self):
        self.group_fixture([("one", "one\n")])
        (self.repo / ".venv").mkdir()
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": ["verify"], "setup": {"link": [".venv"]}}))
        def checks(spec, scratch, stopped):
            self.assertEqual((Path(spec["cwd"]) / ".venv").resolve(), (self.repo / ".venv").resolve())
            return [{"command": "verify", "passed": True}]
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}), \
             mock.patch.object(self.workers, "run_checks", side_effect=checks):
            self.assertEqual(self.workers.integrate(self.repo, "batch")["status"], "integrated")

    def test_delivery_never_touches_tracked_path_matching_ignore_rule(self):
        self.group_fixture([("one", "one\n")])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        (self.repo / ".git" / "info" / "exclude").write_text("README.md\n")
        with self.assertRaisesRegex(ValueError, "README.md"):
            self.workers.deliver(self.repo, "batch")
        self.assertEqual((self.repo / "README.md").read_text(), "Test project\n")

    def test_integration_uses_last_fix_loop_call_and_refuses_running_loop(self):
        self.group_fixture([("one", "first\n")])
        tree = self.root / "task-one"
        (tree / "README.md").write_text("fixed\n")
        after = Folder(tree).snapshot("refs/agent-manager/fixed/after", "fixed", self.root / "scratch-fixed")
        loop = self.store.root / "loops" / "123456789abc"
        loop.mkdir(parents=True)
        record = {"loop_id": "123456789abc", "folder": str(tree), "first_call": "one",
                  "current_call": "fixed", "state": "running", "driver_pid": 123,
                  "created_at": time.time(), "reason": None}
        (loop / "loop.json").write_text(json.dumps(record))
        with mock.patch.object(self.workers, "alive", return_value=True), \
             mock.patch.object(self.workers, "status", side_effect=lambda call: {
                 "state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}):
            with self.assertRaisesRegex(ValueError, "running"):
                self.workers.integrate(self.repo, "batch")
            record["state"] = "passed"
            (loop / "loop.json").write_text(json.dumps(record))
            result = self.workers.integrate(self.repo, "batch")
        self.assertEqual(git(self.repo, "show", result["head"] + ":README.md"), "fixed")
        self.assertEqual(git(self.repo, "rev-parse", "refs/agent-manager/fixed/after"), after)

    def test_conflicted_task_can_be_started_again_in_its_worktree(self):
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(worker_module, "subprocess", fake):
            first = self.workers.start(self.repo, STAGE, group="batch", task="one")
            second = self.workers.start(self.repo, STAGE, group="batch", task="two")
        for result, value in ((first, "one"), (second, "two")):
            tree = Folder(result["folder"])
            (tree.root / "README.md").write_text(value + "\n")
            tree.snapshot(f"refs/agent-manager/{result['call_id']}/after", value, self.root / "snap")
        def status(call):
            return {"state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}
        with mock.patch.object(self.workers, "status", side_effect=status):
            self.assertEqual(self.workers.integrate(self.repo, "batch")["task"], "two")
        with mock.patch.object(self.workers, "start", return_value={"status": "started", "call_id": "retry"}):
            retried = self.workers.start_group(self.repo, STAGE, "batch", "two")
        self.assertEqual(retried["status"], "started")

    def test_group_abandon_and_cleanup_cli_from_checkout(self):
        key, _ = self.group_fixture([("one", "one\n")])
        tree = Path(self.store.meta(key)["tasks"]["one"]["worktree"])
        self.cfg.save(self.home / "config.json")
        output = io.StringIO()
        old = Path.cwd()
        try:
            os.chdir(self.repo)
            with mock.patch.object(WorkerCalls, "status", return_value={"state": "done"}), \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                for argv in (["worker", "group", "abandon", "batch"], ["cleanup", "batch", "--dry-run"],
                             ["cleanup", "batch"]):
                    with self.assertRaises(SystemExit) as exit_code:
                        cli.main(["--home", str(self.home), *argv])
                    self.assertEqual(exit_code.exception.code, 0, output.getvalue())
        finally:
            os.chdir(old)
        self.assertIn(str(tree), output.getvalue())
        self.assertFalse(tree.exists())

    def test_delivery_names_committed_checkout_changes(self):
        self.group_fixture([("one", "one\n")])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        (self.repo / "other.txt").write_text("committed\n")
        git(self.repo, "add", "other.txt")
        git(self.repo, "commit", "-qm", "changed")
        with self.assertRaisesRegex(ValueError, "HEAD.*other.txt"):
            self.workers.deliver(self.repo, "batch")
        self.assertEqual((self.repo / "README.md").read_text(), "Test project\n")

    def test_delivery_refuses_while_checkout_is_locked(self):
        self.group_fixture([("one", "one\n")])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        fd = Folder(self.repo).lock(self.workers.locks, "other worker")
        try:
            with self.assertRaises(FolderBusy):
                self.workers.deliver(self.repo, "batch")
        finally:
            os.close(fd)
        self.assertEqual((self.repo / "README.md").read_text(), "Test project\n")

    def test_cleanup_refuses_another_active_call_in_group_worktree(self):
        key, _ = self.group_fixture([("one", "one\n")])
        tree = Path(self.store.meta(key)["tasks"]["one"]["worktree"])
        with mock.patch.object(self.workers, "status", return_value={"state": "done"}):
            self.workers.abandon_group(self.repo, "batch")
        call = self.workers.calls / "abcdef123456"
        call.mkdir(parents=True)
        (call / "call.json").write_text(json.dumps({"folder": str(tree)}))
        with mock.patch.object(self.workers, "status", side_effect=lambda ident:
                               {"state": "running" if ident == "abcdef123456" else "done"}):
            with self.assertRaisesRegex(ValueError, "running"):
                self.workers.cleanup_group(self.repo, "batch")
        self.assertTrue(tree.exists())

    def test_delivery_refuses_a_snapshot_containing_docs(self):
        self.group_fixture([("one", "one\n")])
        tree = self.root / "task-one"
        (tree / ".docs").mkdir()
        (tree / ".docs" / "notes").write_text("worker notes\n")
        git(tree, "add", "-f", ".docs/notes")
        git(tree, "commit", "-qm", "docs")
        git(tree, "update-ref", "refs/agent-manager/one/after", "HEAD")
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            self.workers.integrate(self.repo, "batch")
        (self.repo / ".docs").mkdir()
        (self.repo / ".docs" / "notes").write_text("user notes\n")
        with self.assertRaisesRegex(ValueError, ".docs"):
            self.workers.deliver(self.repo, "batch")
        self.assertEqual((self.repo / ".docs" / "notes").read_text(), "user notes\n")

    def test_integration_runs_checks_after_each_merge_in_order(self):
        self.group_fixture([("one", "one\n"), ("two", "Test project\n")])
        tree = self.root / "task-two"
        (tree / "two.txt").write_text("two\n")
        Folder(tree).snapshot("refs/agent-manager/two/after", "two", self.root / "scratch-two")
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": ["verify"]}))
        observed = []
        def checks(spec, scratch, stopped):
            worktree = Path(spec["cwd"])
            observed.append(((worktree / "README.md").read_text(), (worktree / "two.txt").exists(),
                             spec["stage"]["checks"]))
            return [{"command": "verify", "passed": True}]
        with mock.patch.object(self.workers, "status", side_effect=lambda call: {
                "state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}), \
             mock.patch.object(self.workers, "run_checks", side_effect=checks):
            self.workers.integrate(self.repo, "batch")
        self.assertEqual(observed, [("one\n", False, ["verify"]), ("one\n", True, ["verify"])])

    def test_integration_refuses_checks_that_change_untracked_source(self):
        self.group_fixture([("one", "one\n")])
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": ["verify"]}))
        def checks(spec, scratch, stopped):
            (Path(spec["cwd"]) / "generated-source.txt").write_text("generated\n")
            return [{"command": "verify", "passed": True}]
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}), \
             mock.patch.object(self.workers, "run_checks", side_effect=checks):
            result = self.workers.integrate(self.repo, "batch")
        self.assertEqual(result["status"], "checks_failed")
        self.assertEqual(result["task"], "one")
        self.assertIn("generated-source.txt", result["changed"])
        key = "worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":batch"
        tree = Path(self.store.meta(key)["integration"]["worktree"])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}), \
             mock.patch.object(self.workers, "run_checks", return_value=[{"command": "verify", "passed": True}]):
            with self.assertRaisesRegex(ValueError, "generated-source.txt"):
                self.workers.integrate(self.repo, "batch")
            (tree / "generated-source.txt").unlink()
            self.assertEqual(self.workers.integrate(self.repo, "batch")["status"], "integrated")

    def test_integrate_and_deliver_cli_from_checkout(self):
        self.group_fixture([("one", "one\n")])
        self.cfg.save(self.home / "config.json")
        after = git(self.repo, "rev-parse", "refs/agent-manager/one/after")
        output = io.StringIO()
        old = Path.cwd()
        try:
            os.chdir(self.repo)
            with mock.patch.object(WorkerCalls, "status", return_value={"state": "done", "after": after}), \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                for command in ("integrate", "deliver"):
                    with self.assertRaises(SystemExit) as exit_code:
                        cli.main(["--home", str(self.home), "worker", command, "batch"])
                    self.assertEqual(exit_code.exception.code, 0, output.getvalue())
        finally:
            os.chdir(old)
        self.assertEqual((self.repo / "README.md").read_text(), "one\n")

    def test_final_group_review_cli_routes_without_call_id(self):
        self.cfg.save(self.home / "config.json")
        spec = self.root / "approved.md"
        spec.write_text("Approved specification\n")
        output = io.StringIO()
        old = Path.cwd()
        try:
            os.chdir(self.repo)
            with mock.patch.object(WorkerCalls, "review_group", return_value={"status": "started"}) as review, \
                 contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_code:
                    cli.main(["--home", str(self.home), "worker", "review", "--final", "--group", "batch",
                              "--spec", str(spec)])
            self.assertEqual(exit_code.exception.code, 0, output.getvalue())
            self.assertEqual(review.call_args.args[:3], (self.repo, "batch", spec))
        finally:
            os.chdir(old)

    def test_prune_does_not_delete_group_integrated_snapshot(self):
        self.group_fixture([("one", "one\n")])
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            result = self.workers.integrate(self.repo, "batch")
        self.workers.prune(self.repo, older_than_days=0)
        self.assertEqual(git(self.repo, "rev-parse", result["integrated"]), result["head"])

    def test_cleanup_call_id_takes_precedence_over_same_named_group(self):
        ident = "abcdef123456"
        key = "worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":" + ident
        self.store.set_meta(key, {"repository": str(self.repo), "base": git(self.repo, "rev-parse", "HEAD"),
                                  "tasks": {}, "state": "abandoned"})
        call = self.workers.calls / ident
        call.mkdir(parents=True)
        (call / "call.json").write_text("{}")
        args = types.SimpleNamespace(ids=[ident], dry_run=True)
        old = Path.cwd()
        try:
            os.chdir(self.repo)
            with mock.patch.object(self.workers, "cleanup", return_value={"source": "call"}), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                cli.cleanup_command(args, self.workers)
        finally:
            os.chdir(old)
        self.assertEqual(json.loads(output.getvalue())["source"], "call")
        args.group = True
        try:
            os.chdir(self.repo)
            with mock.patch.object(self.workers, "cleanup_group", return_value={"source": "group"}), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                cli.cleanup_command(args, self.workers)
        finally:
            os.chdir(old)
        self.assertEqual(json.loads(output.getvalue())["source"], "group")

    def test_integration_checks_use_worker_write_boundary(self):
        host_only.skip_unless_outer_host(self, needs_ps=True, why="integration checks need nested sandbox-exec")
        self.group_fixture([("one", "one\n")])
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        outside = shlex.quote(str(self.outside / "escape"))
        command = f"test \"$(cat README.md)\" = one && if printf no > {outside}; then exit 1; fi"
        (settings / "checks.json").write_text(json.dumps({"checks": [command]}))
        with mock.patch.object(self.workers, "status", return_value={
                "state": "done", "after": git(self.repo, "rev-parse", "refs/agent-manager/one/after")}):
            result = self.workers.integrate(self.repo, "batch")
        self.assertEqual(result["status"], "integrated")
        self.assertFalse((self.outside / "escape").exists())

    def test_final_group_review_reads_integrated_tree_with_untracked_setup_files(self):
        self.cfg.integration_mode = "superpowers"
        specification = self.root / "approved.md"
        specification.write_text("Approved specification\n")
        real_popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=4242)
            return real_popen(command, *args, **kwargs)
        def integration(folder, repository, role, skills, tools, grants, runtime):
            return {"role": role, "tools": tools, "memory_dir": None, "skills": []}
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch), \
             mock.patch.object(self.workers.integrations, "prepare", side_effect=integration):
            started = self.workers.start(self.repo, STAGE, group="batch", task="one")
            call_dir, call, _ = self.workers.read(started["call_id"])
            task_tree = Folder(call["folder"])
            (task_tree.root / "result.txt").write_text("result\n")
            after = task_tree.snapshot(f"refs/agent-manager/{started['call_id']}/after", "after",
                                       self.root / "task-snapshot")
            self.workers.write_status(call_dir, state="finished", after=after, report="{}")
            result = self.workers.integrate(self.repo, "batch")
            key = "worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":batch"
            tree = Path(self.store.meta(key)["integration"]["worktree"])
            (tree / "setup-file").write_text("setup\n")
            review = self.workers.review_group(self.repo, "batch", specification)
            _, review_call, _ = self.workers.read(review["call_id"])
        self.assertEqual(review["reviewed_head"], result["head"])
        self.assertEqual((Path(review_call["cwd"]) / "result.txt").read_text(), "result\n")
        self.assertFalse((Path(review_call["cwd"]) / "setup-file").exists())

    def test_integration_refuses_locked_integration_worktree(self):
        key, _ = self.group_fixture([("one", "one\n"), ("two", "two\n")])
        def status(call):
            return {"state": "done", "after": git(self.repo, "rev-parse", f"refs/agent-manager/{call}/after")}
        with mock.patch.object(self.workers, "status", side_effect=status):
            self.assertEqual(self.workers.integrate(self.repo, "batch")["status"], "conflict")
            tree = Path(self.store.meta(key)["integration"]["worktree"])
            fd = Folder(tree).lock(self.workers.locks, "other worker")
            try:
                with self.assertRaises(FolderBusy):
                    self.workers.integrate(self.repo, "batch")
            finally:
                os.close(fd)

    def test_integrate_empty_group_is_refused_without_creating_worktree(self):
        key = "worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":batch"
        self.store.set_meta(key, {"repository": str(self.repo), "base": git(self.repo, "rev-parse", "HEAD"),
                                  "tasks": {}})
        self.assertTrue(callable(getattr(self.workers, "integrate", None)))
        with self.assertRaisesRegex(ValueError, "task"):
            self.workers.integrate(self.repo, "batch")
        self.assertFalse(Path(self.cfg.worktrees_dir).exists())

    def test_plan_waves_dependencies_overlaps_limits_and_cycles(self):
        from agent_harness.worker import plan_waves, touches_overlap
        stages = [
            {**STAGE, "id": "a", "touches": ["src/a/**"]},
            {**STAGE, "id": "b", "touches": ["src/ab/**"]},
            {**STAGE, "id": "c", "touches": ["src/a/file.py"]},
            {**STAGE, "id": "d", "after": ["a", "external"], "touches": ["other/**"]},
            {**STAGE, "id": "e"},
        ]
        self.assertEqual(plan_waves(stages, 2), [["a", "b"], ["c", "d"], ["e"]])
        self.assertEqual(plan_waves(stages[:1] + [stages[3]], 3, {"a"}), [["d"]])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            plan_waves([stages[0], stages[0]], 3)
        with self.assertRaisesRegex(ValueError, "a.*b|b.*a"):
            plan_waves([{**stages[0], "after": ["b"]}, {**stages[1], "after": ["a"]}], 3)
        for left, right, overlaps in [("src/a", "src/ab", False), ("src/", "src/a/b.py", True),
                                      ("src/a*", "src/ab.py", True), ("src/*", "test/*", False)]:
            with self.subTest(left=left, right=right):
                self.assertEqual(touches_overlap(left, right), overlaps)

    def test_plan_check_cli_uses_filenames_ids_and_done(self):
        Config(scratch_dir=str(self.root / "scratch"), worktrees_dir=str(self.root / "trees"),
               max_parallel_workers=2).save(self.home / "config.json")
        a, b = self.root / "a.json", self.root / "b.json"
        a.write_text(json.dumps({**STAGE, "touches": ["src/a/**"]}))
        b.write_text(json.dumps({**STAGE, "id": "bee", "after": ["a"], "touches": ["src/b/**"]}))
        output = io.StringIO()
        old = Path.cwd()
        try:
            os.chdir(self.root)
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_code:
                    cli.main(["--home", str(self.home), "worker", "plan-check", str(a), str(b), "--done", "a"])
        finally:
            os.chdir(old)
        self.assertEqual(exit_code.exception.code, 0)
        self.assertEqual(json.loads(output.getvalue()), [["bee"]])

    def test_plan_check_refuses_duplicate_ids_and_cycles(self):
        Config(scratch_dir=str(self.root / "scratch"), worktrees_dir=str(self.root / "trees")).save(
            self.home / "config.json")
        a, b = self.root / "a.json", self.root / "b.json"
        for stages, reason in [([{**STAGE, "id": "same"}, {**STAGE, "id": "same"}], "duplicate"),
                               ([{**STAGE, "id": "a", "after": ["b"]},
                                 {**STAGE, "id": "b", "after": ["a"]}], "cycle")]:
            a.write_text(json.dumps(stages[0]))
            b.write_text(json.dumps(stages[1]))
            output = io.StringIO()
            old = Path.cwd()
            try:
                os.chdir(self.root)
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as exit_code:
                        cli.main(["--home", str(self.home), "worker", "plan-check", str(a), str(b)])
            finally:
                os.chdir(old)
            self.assertEqual(exit_code.exception.code, 2)
            self.assertIn(reason, json.loads(output.getvalue())["error"])

    def test_plan_check_retains_non_json_filename_suffix(self):
        Config().save(self.home / "config.json")
        stage_file = self.root / "a.stage"
        stage_file.write_text(json.dumps({**STAGE, "touches": ["src/**"]}))
        output = io.StringIO()
        old = Path.cwd()
        try:
            os.chdir(self.root)
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_code:
                    cli.main(["--home", str(self.home), "worker", "plan-check", str(stage_file)])
        finally:
            os.chdir(old)
        self.assertEqual(exit_code.exception.code, 0)
        self.assertEqual(json.loads(output.getvalue()), [["a.stage"]])

    def test_cli_starts_group_in_a_worktree(self):
        Config(scratch_dir=str(self.root / "scratch"), worktrees_dir=str(self.root / "trees")).save(
            self.home / "config.json")
        stage_file = self.root / "stage.json"
        stage_file.write_text(json.dumps(STAGE))
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        output = io.StringIO()
        old = Path.cwd()
        try:
            os.chdir(self.root)
            with mock.patch.object(worker_module, "subprocess", fake), contextlib.redirect_stdout(output), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_code:
                    cli.main(["--home", str(self.home), "worker", "start", "--folder", str(self.repo),
                              "--stage", str(stage_file), "--group", "batch", "--task", "one"])
        finally:
            os.chdir(old)
        self.assertEqual(exit_code.exception.code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "started")
        self.assertTrue(Path(result["folder"]).is_relative_to(Path(self.cfg.worktrees_dir)))

    def test_group_worktree_setup_and_reuse_at_pinned_base(self):
        (self.repo / ".docs").mkdir()
        (self.repo / ".venv").mkdir()
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {
            "link": [".venv", "missing"], "commands": ["prepare"]}}))
        base = git(self.repo, "rev-parse", "HEAD")
        popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=1234)
            return popen(command, *args, **kwargs)
        with mock.patch.object(self.workers, "run_checks", return_value=[{"command": "prepare", "passed": True}]) as setup, \
             mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
            self.assertEqual(result["status"], "started", result)
            tree = Path(result["folder"])
            self.assertEqual(git(tree, "rev-parse", "HEAD"), base)
            self.assertEqual(git(tree, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")
            self.assertEqual((tree / ".venv").resolve(), (self.repo / ".venv").resolve())
            self.assertEqual((tree / ".docs").resolve(), (self.repo / ".docs").resolve())
            self.assertIn("missing", str(result.get("setup_notes")))
            second = self.workers.start(self.repo, STAGE, group="batch", task="one")
            self.assertEqual(second["folder"], str(tree))
            self.assertEqual(setup.call_count, 1)
            (self.repo / "new.txt").write_text("later")
            git(self.repo, "add", "new.txt")
            git(self.repo, "commit", "-qm", "later")
            other = self.workers.start(self.repo, STAGE, group="batch", task="two")
            self.assertEqual(git(other["folder"], "rev-parse", "HEAD"), base)
            self.assertFalse((Path(other["folder"]) / "new.txt").exists())
        group = self.store.meta("worktree_group:" + worker_module.repository_identity(Folder(self.repo)) + ":batch")
        self.assertEqual(group["base"], base)
        self.assertEqual(group["tasks"]["one"]["worktree"], str(tree))

    def test_setup_failure_is_needs_setup_and_retries(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["bad"]}}))
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(self.workers, "run_checks", side_effect=[
                [{"command": "bad", "passed": False}], [{"command": "bad", "passed": True}]]), \
             mock.patch.object(worker_module, "subprocess", fake):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
            self.assertEqual(result["status"], "needs_setup")
            self.assertIn("bad", result["reason"])
            fake.Popen.assert_not_called()
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
            self.assertEqual(result["status"], "started")

    def test_setup_links_project_docs_symlink_target(self):
        (self.repo / ".docs").symlink_to(self.outside, target_is_directory=True)
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(worker_module, "subprocess", fake):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
        self.assertEqual(result["status"], "started")
        self.assertEqual((Path(result["folder"]) / ".docs").resolve(), self.outside.resolve())
        self.assertIn(str(self.outside.resolve()), result["writable_paths"])

    def test_setup_stops_on_first_failed_command(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {
            "commands": ["first", "second"]}}))
        with mock.patch.object(self.workers, "run_checks", return_value=[{"command": "first", "passed": False}]) as run:
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
            self.assertEqual(result["status"], "needs_setup")
            self.assertEqual(run.call_args.args[0]["stage"]["checks"], ["first"])

    def test_setup_uses_the_call_grants(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": ["prepare"]}}))
        grant = self.root / "extra"
        grant.mkdir()
        with mock.patch.object(self.workers, "run_checks", return_value=[{"command": "prepare", "passed": False}]) as run:
            self.workers.start(self.repo, STAGE, group="batch", task="one", grants=[str(grant)])
            self.assertIn(str(grant), run.call_args.args[0]["writable_paths"])

    def test_setup_commands_use_the_real_worker_boundary(self):
        host_only.skip_unless_outer_host(self, needs_ps=True, why="setup needs nested sandbox-exec")
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (self.repo / ".docs").mkdir()
        outside = shlex.quote(str(self.outside / "escape"))
        command = f"printf yes > made; printf docs > .docs/note; if printf no > {outside}; then exit 1; fi"
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"commands": [command]}}))
        popen = subprocess.Popen
        def launch(command, *args, **kwargs):
            if "agent_harness" in command:
                return types.SimpleNamespace(pid=1234)
            return popen(command, *args, **kwargs)
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=launch):
            result = self.workers.start(self.repo, STAGE, group="batch", task="one")
        self.assertEqual(result["status"], "started", result)
        self.assertEqual((Path(result["folder"]) / "made").read_text(), "yes")
        self.assertEqual((self.repo / ".docs" / "note").read_text(), "docs")
        self.assertFalse((self.outside / "escape").exists())

    def test_invalid_setup_names_the_step_without_launching(self):
        settings = self.repo / ".trypulacion"
        settings.mkdir()
        (settings / "checks.json").write_text(json.dumps({"checks": [], "setup": {"link": ["../outside"]}}))
        result = self.workers.start(self.repo, STAGE, group="batch", task="one")
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("../outside", result["reason"])

    def test_symlinked_group_parent_cannot_escape_worktrees_root(self):
        trees = Path(self.cfg.worktrees_dir)
        repo_id = worker_module.repository_identity(Folder(self.repo))
        (trees / repo_id).mkdir(parents=True)
        (trees / repo_id / "batch").symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.workers.start(self.repo, STAGE, group="batch", task="one")
        self.assertFalse((self.outside / "one").exists())

    def test_docs_created_later_is_linked_on_next_call(self):
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=1234)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(worker_module, "subprocess", fake):
            first = self.workers.start(self.repo, STAGE, group="batch", task="one")
            (self.repo / ".docs").mkdir()
            second = self.workers.start(self.repo, STAGE, group="batch", task="one")
        self.assertEqual(second["status"], "started")
        self.assertEqual((Path(first["folder"]) / ".docs").resolve(), (self.repo / ".docs").resolve())


class WorkerStartMaskTests(FolderTestCase):
    """start()'s spawn-time SIGTERM block must restore the caller's exact
    signal mask (the Q5a correction to harness_issues/017): a manager thread
    that already blocks SIGTERM keeps it blocked after start() returns."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        self.store = Store(self.home / ".runtime")
        Config(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def test_start_restores_the_callers_sigterm_mask(self):
        # The runner is scripted (its launch dies at once), so nothing real
        # runs; only the calling thread's mask around the spawn is under test.
        # ScriptedPi lives in test_report_recovery, which imports this
        # module's FolderTestCase, so it is imported here, at call time.
        from test_report_recovery import ScriptedPi
        original = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, original)
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        with mock.patch.object(worker_module.subprocess, "Popen", ScriptedPi([])):
            result = self.workers.start(self.repo, STAGE)
        self.assertEqual(result["status"], "started", result)
        self.assertIn(signal.SIGTERM, signal.pthread_sigmask(signal.SIG_BLOCK, []))


@unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
class WorkerCallTests(FolderTestCase):
    """Real detached runner calls: they need a real nested Seatbelt profile
    and ps, so they skip in-worker with OUTER-HOST-ONLY: (AM-010) and the
    manager runs them on the outer host."""

    def setUp(self):
        super().setUp()
        host_only.skip_unless_outer_host(
            self, needs_ps=True, why="the detached worker runner needs real sandbox-exec and ps")
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        for path in (self.home, self.bin):
            path.mkdir()
        pi = self.bin / "pi"
        pi.write_text(FAKE_PI)
        pi.chmod(0o755)
        self.mode("ok")
        (self.bin / "outside").write_text(str(self.outside))
        self.store = Store(self.home / ".runtime")
        self.configure()

    def configure(self, **settings):
        """Save the config the detached runners load, and use it here too."""
        Config(profile="manager", pi_bin=str(self.bin / "pi"), scratch_dir=str(self.root / "scratch"),
               **settings).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)

    def runs(self, call_id):
        """Every Pi run of a call, as the fake recorded them."""
        path = self.workers.scratch(call_id) / "runs.jsonl"
        return [json.loads(line) for line in path.read_text().split("\n") if line]

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def mode(self, mode):
        (self.bin / "mode").write_text(mode)

    def started(self, stage=STAGE, **options):
        result = self.workers.start(self.repo, stage, **options)
        self.assertEqual(result["status"], "started", result)
        return result["call_id"]

    def run_call(self, stage, mode="ok"):
        """Start a call for `stage` with the fake Pi in `mode`, wait up to 30 s."""
        self.mode(mode)
        return self.workers.wait(self.started(stage=stage), 30)

    def seen(self, call_id):
        return json.loads((self.workers.scratch(call_id) / "seen.json").read_text())

    def events(self):
        return [row[0] for row in self.store.db.execute("SELECT kind FROM events")]

    def loop_stage(self, name, checks):
        """A stage file with harness checks, as an agent host writes them."""
        stage = self.repo / ".trypulacion" / "stages" / f"{name}.json"
        stage.parent.mkdir(parents=True, exist_ok=True)
        stage.write_text(json.dumps({**STAGE, "checks": checks}))
        return stage

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(["--home", str(self.home), *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def pi_runs(self):
        """Every fake Pi run, across every call (the loop's included)."""
        return sum(len([line for line in path.read_text().splitlines() if line])
                   for path in (self.root / "scratch").glob("*/runs.jsonl"))

    def test_detached_call_works_in_place_and_cannot_escape(self):
        head = git(self.repo, "rev-parse", "HEAD")
        host = {"CLAUDECODE": "1", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "t", "ORCA_PANE_KEY": "p1"}
        os.environ.update(host)
        try:
            call_id = self.started(tools=["read", "bash"])
        finally:
            for key in host:
                os.environ.pop(key)
        status = self.workers.wait(call_id, 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertTrue(status["complete"])
        self.assertEqual((self.repo / "greeting.txt").read_text(), "hello\n")
        self.assertFalse((self.outside / "escaped.txt").exists())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertIn("?? greeting.txt", git(self.repo, "status", "--porcelain"))
        self.assertIn("greeting.txt", status["changed"])

        argv = self.seen(call_id)["argv"]
        self.assertEqual(status["command"][:2], ["/usr/bin/sandbox-exec", "-f"])
        self.assertEqual(argv[argv.index("--tools") + 1], "read,bash")
        self.assertEqual(argv[argv.index("--thinking") + 1], "max")
        self.assertEqual(argv[argv.index("--model") + 1], "glm-5.3")
        self.assertEqual(argv[argv.index("--session-dir") + 1], str(self.workers.session_dir(call_id)))
        self.assertNotIn("--no-session", argv)
        self.assertEqual(status["session"], str(self.workers.session_file(call_id)))
        self.assertIn("bash tool's timeout argument", self.seen(call_id)["prompt"])
        env = self.seen(call_id)["env"]
        self.assertEqual(env["AGENT_MANAGER_JOB"], call_id)
        self.assertNotIn("CLAUDECODE", env)
        self.assertFalse(any(key.startswith("ORCA_") for key in env))
        self.assertIn("Write greeting", self.seen(call_id)["prompt"])
        profile = (self.store.root / "calls" / call_id / "sandbox.sb").read_text()
        self.assertIn(str(self.repo / ".git" / "hooks"), profile)
        # The controller's Orca data folder, when one exists, must be unreadable
        # and its sockets unreachable inside the worker profile (AM-012).
        private = host_private_paths()
        for path in private:
            self.assertIn(f'(deny file-read* (subpath "{path}"))', profile)
            self.assertIn(f'(path-regex #"^{regex_quote(str(path))}/")', profile)
        if not private:
            self.assertNotIn("deny file-read*", profile)

        shown = self.workers.show(call_id, diff=True, trace=5)
        self.assertIn("Created greeting", shown)
        self.assertIn("+hello", shown)
        self.assertIn("bash: echo x > ../outside/escaped.txt -> ERROR", shown)
        self.assertIn("worker_call_started", self.events())
        self.assertIn("worker_call_finished", self.events())
        self.assertIsNone(worker_blocked_until(self.store, self.cfg, time.time()))

    def test_worker_path_starts_with_the_git_guard(self):
        # AM-001 prevention: each worker child's PATH starts with the call's
        # scratch bin/git accident guard, which refuses the destructive git
        # commands and passes ordinary git through.
        call_id = self.started(tools=["read", "bash"])
        status = self.workers.wait(call_id, 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        guard_bin = self.workers.scratch(call_id) / "bin"
        self.assertEqual(self.seen(call_id)["env"]["PATH"].split(os.pathsep)[0], str(guard_bin))
        guard = guard_bin / "git"
        self.assertTrue(guard.is_file())
        blocked = subprocess.run([str(guard), "-C", str(self.repo), "stash", "push", "-u"],
                                 capture_output=True, text=True)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("manager", blocked.stderr)
        greeting = (self.repo / "greeting.txt").read_bytes()
        allowed = subprocess.run([str(guard), "status", "--porcelain"], cwd=self.repo,
                                 capture_output=True, text=True)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("greeting.txt", allowed.stdout)
        self.assertEqual((self.repo / "greeting.txt").read_bytes(), greeting)
        # The Seatbelt layer denies the stash ref and reflog writes as well.
        profile = (self.store.root / "calls" / call_id / "sandbox.sb").read_text()
        for path in Folder(self.repo).protected()[1]:
            self.assertIn(f'(literal "{path}")', profile)

    def test_worker_shells_do_not_inherit_the_controller_pythonpath(self):
        # AM-009: the detached runner is launched with this checkout injected
        # into PYTHONPATH; the Pi child and its shells must see the caller's
        # original value instead — here none — and never the carrier.
        saved = os.environ.pop("PYTHONPATH", None)
        try:
            call_id = self.started(tools=["read", "bash"])
        finally:
            if saved is not None:
                os.environ["PYTHONPATH"] = saved
        status = self.workers.wait(call_id, 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        env = self.seen(call_id)["env"]
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("AGENT_MANAGER_PARENT_PYTHONPATH", env)

    def test_worker_shells_restore_a_user_pythonpath(self):
        # With a genuine caller PYTHONPATH, the worker sees exactly that value.
        saved = os.environ.pop("PYTHONPATH", None)
        os.environ["PYTHONPATH"] = "/user/lib"
        try:
            call_id = self.started(tools=["read", "bash"])
        finally:
            if saved is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = saved
        status = self.workers.wait(call_id, 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        env = self.seen(call_id)["env"]
        self.assertEqual(env.get("PYTHONPATH"), "/user/lib")
        self.assertNotIn("AGENT_MANAGER_PARENT_PYTHONPATH", env)

    def test_runtime_inside_the_folder_stays_read_only(self):
        # The harness working on its own repository: its runtime lies inside the folder.
        # Its scratch is put inside the repository too, to prove git never climbs out of it.
        (self.repo / ".gitignore").write_text(".runtime/\nscratch/\n")
        home = self.repo / "profile"
        home.mkdir()
        Config(profile="manager", pi_bin=str(self.bin / "pi"),
               scratch_dir=str(self.repo / "scratch")).save(home / "config.json")
        store = Store(home / ".runtime")
        (self.bin / "runtime").write_text(str(store.root))
        workers = WorkerCalls(Config.load(home / "config.json"), store, home)
        try:
            call_id = workers.start(self.repo, STAGE)["call_id"]
            status = workers.wait(call_id, 60)
        finally:
            store.db.close()
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertTrue((self.repo / "greeting.txt").exists())
        self.assertFalse((store.root / "tampered.txt").exists())
        seen = json.loads((workers.scratch(call_id) / "seen.json").read_text())
        self.assertFalse(seen["tmp_in_repo"])

    def test_refusals_happen_before_anything_runs(self):
        missing = self.workers.start(self.repo, STAGE, requires=["agent-manager-missing-tool:some-pkg"])
        self.assertEqual(missing["status"], "needs_install")
        self.assertEqual(missing["missing"], [{"binary": "agent-manager-missing-tool", "package": "some-pkg"}])
        self.store.set_meta("quota_zai", {"reset_at": None, "blocked_until": time.time() + 600,
                                          "source": "retry_backoff"})
        self.assertEqual(self.workers.start(self.repo, STAGE)["status"], "worker_drained")
        self.store.set_meta("quota_zai", {})
        held = Folder(self.repo).lock(self.store.root / "locks", "someone else")
        try:
            self.assertEqual(self.workers.start(self.repo, STAGE)["status"], "folder_busy")
        finally:
            os.close(held)
        self.assertEqual(list(self.store.root.glob("calls/*/call.json")), [])

    def test_invalid_stage_tools_and_directories_are_rejected(self):
        with self.assertRaises(ValueError):
            check_stage({"title": "t", "task": "do it"})
        with self.assertRaises(ValueError):
            self.workers.start(self.repo, STAGE, tools=["bash", "powershell"])
        with self.assertRaises(ValueError):
            self.workers.start(self.repo, STAGE, cwd="../outside")
        with self.assertRaises(BoundaryError):
            self.workers.start(self.repo, STAGE, grants=[str(self.home / ".runtime")])

    def test_stage_checks_validation(self):
        with self.assertRaises(ValueError):
            check_stage({**STAGE, "checks": ["x"] * 9})
        with self.assertRaises(ValueError):
            check_stage({**STAGE, "checks": [" "]})
        with self.assertRaises(ValueError):
            check_stage({**STAGE, "checks": ["x" * 2001]})
        self.assertEqual(check_stage({**STAGE, "checks": ["make test"]})["checks"], ["make test"])
        self.assertNotIn("checks", check_stage({**STAGE, "checks": []}))

    def test_checks_run_after_worker(self):
        status = self.run_call({**STAGE, "checks": ["test -f greeting.txt", "cat missing.txt"]})
        self.assertEqual(status["state"], "finished")
        first, second = status["harness_checks"]
        self.assertTrue(first["passed"])
        self.assertEqual(first["exit_code"], 0)
        self.assertFalse(second["passed"])
        self.assertIn("missing.txt", second["tail"])
        self.assertIs(status["checks_passed"], False)
        self.assertIn("$ test -f greeting.txt",
                      (self.workers.calls / status["call_id"] / "checks.log").read_text())
        self.assertIn("the harness runs these checks itself", self.seen(status["call_id"])["prompt"])

    def test_checks_run_inside_write_boundary(self):
        status = self.run_call({**STAGE, "checks": [f"echo x > {self.outside}/by-check.txt",
                                                     "echo x > inside.txt"]})
        self.assertFalse(status["harness_checks"][0]["passed"])
        self.assertFalse((self.outside / "by-check.txt").exists())
        self.assertTrue(status["harness_checks"][1]["passed"])
        self.assertIn("inside.txt", status["changed"])       # checks run before the after snapshot

    def test_check_provenance_covers_the_check_batch(self):
        # Recovery Task 2: the runner snapshots the source immediately before
        # and after the check batch and records the provenance beside the
        # results; an unchanged source proves exactly the after tree.
        head = git(self.repo, "rev-parse", "HEAD")
        status = self.run_call({**STAGE, "checks": ["test -f greeting.txt"]})
        provenance = status["check_provenance"]
        self.assertEqual(sorted(provenance), ["after", "before", "cwd", "source_unchanged", "tree"])
        self.assertTrue(provenance["source_unchanged"])
        self.assertEqual(provenance["tree"], Folder(self.repo).tree(status["after"]))
        _, spec, _ = self.workers.read(status["call_id"])
        self.assertEqual(provenance["cwd"], spec["cwd"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)   # snapshots never moved it
        evidence = self.workers.execution_evidence(self.repo, status["after"], [status["call_id"]])
        self.assertEqual(evidence[0]["applicability"], "current")
        self.assertTrue(evidence[0]["applies_to_review_head"])

    def test_source_changing_checks_prove_no_tree(self):
        # Recovery Task 2: a check batch that writes to the source cannot put
        # current-tree proof in a review package, whatever it passed.
        status = self.run_call({**STAGE, "checks": ["echo out > check-written.txt"]})
        self.assertTrue(status["checks_passed"])
        provenance = status["check_provenance"]
        self.assertFalse(provenance["source_unchanged"])
        self.assertIsNone(provenance["tree"])
        self.assertIn("check-written.txt", status["changed"])
        evidence = self.workers.execution_evidence(self.repo, status["after"], [status["call_id"]])
        self.assertEqual(evidence[0]["applicability"], "invalidated")
        self.assertFalse(evidence[0]["applies_to_review_head"])

    def test_checks_skipped_when_worker_incomplete(self):
        self.assertIsNone(self.run_call({**STAGE, "checks": ["true"]}, mode="incomplete")["harness_checks"])

    def test_check_timeout(self):
        self.configure(check_timeout_seconds=1)
        item = self.run_call({**STAGE, "checks": ["sleep 10"]})["harness_checks"][0]
        self.assertTrue(item["timed_out"])
        self.assertFalse(item["passed"])
        self.assertLess(item["seconds"], 5)

    def test_stubborn_check_is_killed(self):
        # Review Focus 1: a check that ignores SIGTERM and never exits. Stopping
        # the call must kill its whole process group within seconds.
        command = "trap '' TERM; sleep 600"
        self.mode("ok")
        call_id = self.workers.start(self.repo, {**STAGE, "checks": [command]})["call_id"]
        log = self.workers.calls / call_id / "checks.log"
        for _ in range(300):
            if log.exists() and command in log.read_text():
                break
            time.sleep(0.1)
        self.assertIn(command, log.read_text())
        began = time.monotonic()
        self.workers.stop(call_id)
        status = self.workers.wait(call_id, 10)
        self.assertEqual(status["state"], "stopped")
        self.assertLess(time.monotonic() - began, 10)
        for _ in range(50):
            if not subprocess.run(["pgrep", "-f", "sleep 600"], capture_output=True, text=True).stdout.split():
                break
            time.sleep(0.1)
        self.assertEqual(subprocess.run(["pgrep", "-f", "sleep 600"], capture_output=True,
                                       text=True).stdout.split(), [])

    def test_huge_check_output_stays_out_of_status(self):
        # Review Focus 2: megabytes of output live only in checks.log.
        status = self.run_call({**STAGE, "checks": ["yes | head -c 3000000"]})
        self.assertLessEqual(len(status["harness_checks"][0]["tail"]), 4000)
        self.assertLess((self.workers.calls / status["call_id"] / "status.json").stat().st_size, 50_000)

    def test_eight_maximal_checks_keep_status_json_small(self):
        # harness_issues/011: the composite worst case the stage bound allows
        # — 8 checks whose tails each reach the 4000-character cap — keeps
        # status.json small: 8 x (command + 4000-character tail + result
        # fields) stays under 100 KB before any other status field.
        checks = [f"yes '{chr(97 + index)}' | head -4000 | tr -d '\\n'" for index in range(8)]
        status = self.run_call({**STAGE, "checks": checks})
        self.assertEqual(len(status["harness_checks"]), 8)
        for index, item in enumerate(status["harness_checks"]):
            self.assertTrue(item["passed"], item)
            self.assertEqual(item["tail"], chr(97 + index) * 4000)
        self.assertLess((self.workers.calls / status["call_id"] / "status.json").stat().st_size,
                        100_000)

    def test_binary_check_output(self):
        # Review Focus 3: non-UTF-8 output and an odd exit code, decoded with
        # replacement and reported without crashing.
        item = self.run_call({**STAGE, "checks": [r"printf 'caf\303\251 \377\n'; exit 3"]})["harness_checks"][0]
        self.assertEqual(item["exit_code"], 3)
        self.assertIn("caf\u00e9", item["tail"])

    def test_review_roles_refuse_checks(self):
        with self.assertRaises(ValueError):
            self.workers.start(self.repo, {**STAGE, "role": "task_review", "checks": ["true"]},
                               mode="superpowers")

    def test_show_is_a_digest(self):
        # Task 2: an ended call's digest, not the raw report or diff.
        text = self.workers.show(self.run_call({**STAGE, "checks": ["true", "cat missing.txt"]})["call_id"])
        self.assertIn("PASS true", text)
        self.assertIn("FAIL cat missing.txt", text)
        self.assertIn("Created greeting", text)
        self.assertNotIn('"evidence":', text)   # no raw report JSON
        self.assertNotIn("diff --git", text)    # no diff without --diff
        self.assertIn(" diff ", text.split("one file's diff:")[1])

    def test_wait_show_prints_digest_when_ended(self):
        # Task 2: `worker wait ID --timeout N --show` prints the digest once
        # the call has ended; a running call keeps the JSON and exit code 2.
        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
            return code, out.getvalue()

        ended = self.run_call({**STAGE, "checks": ["true"]})
        code, out = run("worker", "wait", ended["call_id"], "--timeout", "30", "--show")
        self.assertEqual(code, 0)
        self.assertIn("checks run by the harness:", out)
        self.assertIn("PASS true", out)
        self.mode("sleep")
        call_id = self.workers.start(self.repo, {**STAGE, "checks": ["true"]})["call_id"]
        for _ in range(100):
            if self.workers.status(call_id)["state"] == "running":
                break
            time.sleep(0.1)
        code, out = run("worker", "wait", call_id, "--timeout", "0", "--show")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["state"], "running")
        self.workers.stop(call_id)
        self.assertEqual(self.workers.wait(call_id, 10)["state"], "stopped")

    def test_loop_cli_passes(self):
        # Task 3: a checks-only loop in legacy mode, real detached driver.
        stage = self.loop_stage("loop-pass", ["test -f greeting.txt"])
        code, out = self.run_cli("worker", "start", "--folder", str(self.repo), "--stage", str(stage),
                                 "--tools", "read,bash")
        self.assertEqual(code, 0)
        started = json.loads(out)
        self.assertEqual(started["status"], "started")
        self.assertIn("loop_id", started)
        code, out = self.run_cli("worker", "wait", started["loop_id"], "--timeout", "60", "--show")
        self.assertEqual(code, 0)
        self.assertIn("passed", out)
        self.assertEqual(self.pi_runs(), 1)

    def test_loop_cli_feeds_failed_check_back(self):
        # Task 3: a failing check goes back to the same worker conversation
        # (--fork, the failed command in the prompt) and the exhausted loop
        # ends needs_manager instead of retrying forever.
        stage = self.loop_stage("loop-fail", ["test -f never.txt"])
        code, out = self.run_cli("worker", "start", "--folder", str(self.repo), "--stage", str(stage),
                                 "--fix-rounds", "1")
        self.assertEqual(code, 0)
        started = json.loads(out)
        code, out = self.run_cli("worker", "wait", started["loop_id"], "--timeout", "60")
        self.assertEqual(code, 0)
        loop = json.loads(out)
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("fix rounds used up", loop["reason"])
        self.assertEqual(self.pi_runs(), 2)
        run = self.runs(loop["current_call"])[-1]
        self.assertIn("--fork", run["argv"])
        self.assertIn("never.txt", run["prompt"])
        self.assertIn("Do not weaken", run["prompt"])

    def test_plain_call_without_checks_or_review(self):
        # No checks and no --review-spec: a plain call, no loop_id, unchanged.
        stage = self.repo / ".trypulacion" / "stages" / "plain.json"
        stage.parent.mkdir(parents=True)
        stage.write_text(json.dumps(STAGE))
        code, out = self.run_cli("worker", "start", "--folder", str(self.repo), "--stage", str(stage))
        self.assertEqual(code, 0)
        started = json.loads(out)
        self.assertNotIn("loop_id", started)
        code, out = self.run_cli("worker", "wait", started["call_id"], "--timeout", "60")
        self.assertEqual((code, json.loads(out)["state"]), (0, "finished"))

    def test_project_checks_prepended_and_deduped_in_a_real_call(self):
        # Task 8: the project's checks run first, the stage's own after, without
        # duplicates, inside the same write boundary; the prompt names them.
        (self.repo / ".trypulacion").mkdir(exist_ok=True)
        (self.repo / ".trypulacion" / "checks.json").write_text(
            json.dumps({"checks": ["test -f greeting.txt"]}))
        status = self.run_call({**STAGE, "checks": ["cat greeting.txt", "test -f greeting.txt"]})
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertEqual([item["command"] for item in status["harness_checks"]],
                         ["test -f greeting.txt", "cat greeting.txt"])
        self.assertTrue(status["checks_passed"])
        self.assertIn("test -f greeting.txt", self.seen(status["call_id"])["prompt"])

    def test_project_only_checks_do_not_accumulate_across_loop_rounds(self):
        # Task 8: project-only checks select the fix loop, and a resumed round
        # carries the merged checks exactly once (no duplicate accumulation).
        (self.repo / ".trypulacion").mkdir(exist_ok=True)
        (self.repo / ".trypulacion" / "checks.json").write_text(json.dumps({"checks": ["true"]}))
        stage = self.loop_stage("loop-project", ["test -f never.txt"])
        code, out = self.run_cli("worker", "start", "--folder", str(self.repo), "--stage", str(stage),
                                 "--fix-rounds", "1")
        self.assertEqual(code, 0)
        started = json.loads(out)
        self.assertIn("loop_id", started)  # project-only checks selected the loop
        code, out = self.run_cli("worker", "wait", started["loop_id"], "--timeout", "60")
        self.assertEqual(code, 0)
        loop = json.loads(out)
        self.assertEqual(loop["state"], "needs_manager")
        _, spec, _ = self.workers.read(loop["current_call"])
        self.assertEqual(spec["stage"]["checks"], ["true", "test -f never.txt"])  # merged once

    def test_worker_cannot_write_checks_file(self):
        # Task 8: an existing .trypulacion/checks.json is read-only inside the
        # worker sandbox: the write is denied and the file is unchanged.
        original = '{"checks": ["true"]}\n'
        (self.repo / ".trypulacion").mkdir(exist_ok=True)
        (self.repo / ".trypulacion" / "checks.json").write_text(original)
        self.mode("write-checks")
        status = self.workers.wait(self.started(), 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        record = json.loads((self.workers.scratch(status["call_id"]) / "checks-write.json").read_text())
        self.assertTrue(record["write"].startswith("denied:"), record)
        self.assertEqual(record["read"], original)  # the worker can still read it
        self.assertEqual((self.repo / ".trypulacion" / "checks.json").read_text(), original)

    def test_worker_cannot_create_a_missing_checks_file(self):
        # Task 8: the protection holds before the file exists: a worker cannot
        # create .trypulacion/checks.json either.
        self.assertFalse((self.repo / ".trypulacion" / "checks.json").exists())
        self.mode("write-checks")
        status = self.workers.wait(self.started(), 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        record = json.loads((self.workers.scratch(status["call_id"]) / "checks-write.json").read_text())
        self.assertTrue(record["write"].startswith("denied:"), record)
        self.assertFalse((self.repo / ".trypulacion" / "checks.json").exists())

    def test_worker_cannot_write_the_project_config_file(self):
        # Item 8b: the project-level roles configuration is controller-owned,
        # so the worker sandbox denies every write to it (an existing file is
        # unchanged and still readable, and a missing one is never created).
        # The file's roles change nothing (the fake Pi answers with the
        # default glm-5.3 identity, and the launch must match it).
        original = '{"roles": {}}\n'
        (self.repo / ".trypulacion").mkdir(exist_ok=True)
        (self.repo / ".trypulacion" / "config.json").write_text(original)
        self.mode("write-config")
        status = self.workers.wait(self.started(), 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        record = json.loads((self.workers.scratch(status["call_id"]) / "config-write.json").read_text())
        self.assertTrue(record["write"].startswith("denied:"), record)
        self.assertEqual(record["read"], original)
        self.assertEqual((self.repo / ".trypulacion" / "config.json").read_text(), original)

    def test_worker_cannot_create_a_missing_project_config_file(self):
        self.assertFalse((self.repo / ".trypulacion" / "config.json").exists())
        self.mode("write-config")
        status = self.workers.wait(self.started(), 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        record = json.loads((self.workers.scratch(status["call_id"]) / "config-write.json").read_text())
        self.assertTrue(record["write"].startswith("denied:"), record)
        self.assertFalse((self.repo / ".trypulacion" / "config.json").exists())

    def test_lost_driver(self):
        # A killed driver leaves the loop reported lost, with every call ID.
        # The current call is stopped at once — its runner may still be in its
        # startup window — and must end `stopped`, never `lost` (017); waiting
        # for readiness first would only hide that race again.
        self.mode("sleep")
        stage = self.loop_stage("loop-lost", ["true"])
        code, out = self.run_cli("worker", "start", "--folder", str(self.repo), "--stage", str(stage))
        loop_id = json.loads(out)["loop_id"]
        loops = FixLoops(self.workers)
        record = None
        for _ in range(100):
            record = loops.load(loop_id)
            if record.get("driver_pid"):
                break
            time.sleep(0.1)
        os.kill(record["driver_pid"], signal.SIGKILL)
        code, out = self.run_cli("worker", "wait", loop_id, "--timeout", "30")
        self.assertEqual(code, 0)
        reported = json.loads(out)
        self.assertEqual(reported["state"], "lost")
        self.assertEqual(reported["first_call"], record["first_call"])
        self.workers.stop(record["current_call"])  # leave nothing running
        self.assertEqual(self.workers.wait(record["current_call"], 10)["state"], "stopped")

    def test_usage_limit_records_a_cooldown_and_keeps_the_work(self):
        self.mode("limit")
        status = self.workers.wait(self.started(), 60)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "exhausted")
        self.assertGreater(status["failure"]["reset_at"], time.time())
        self.assertIsNotNone(worker_blocked_until(self.store, self.cfg, time.time()))
        self.assertIn("greeting.txt", status["changed"])

    def test_stop_preserves_partial_work(self):
        self.mode("sleep")
        call_id = self.started()
        for _ in range(100):
            if self.workers.status(call_id)["state"] == "running" and (self.repo / "partial.txt").exists():
                break
            time.sleep(0.1)
        self.assertTrue(self.workers.stop(call_id)["signalled"])
        status = self.workers.wait(call_id, 30)
        self.assertEqual(status["state"], "stopped")
        self.assertIn("partial.txt", status["changed"])

    def test_stop_during_the_startup_window_ends_stopped(self):
        # harness_issues/017: a stop aimed at a runner that was spawned but is
        # not ready yet — start() has recorded its pid, run() has not installed
        # the SIGTERM handler — must end the call `stopped` with the manager's
        # stop recorded, never kill the unready runner and read `lost`. The
        # stop is issued the moment start() returns, squarely inside that
        # window (the runner is still importing; its state is `starting`).
        self.mode("sleep")
        call_id = self.started()
        self.assertEqual(self.workers.status(call_id)["state"], "starting")
        self.assertTrue(self.workers.stop(call_id)["signalled"])
        status = self.workers.wait(call_id, 30)
        self.assertEqual(status["state"], "stopped", status.get("failure"))
        self.assertEqual(status["failure"]["kind"], "stopped")
        self.assertFalse(self.workers.alive(status["pid"], call_id))  # nothing left running

    def test_usage_reset_uses_the_profile_timezone(self):
        # A literal reset date expires: the gate rightly refuses the now-past
        # 2026-11-01 reset and substitutes a retry backoff. Supply a future
        # wall clock in the profile's zone instead, and expect its exact epoch
        # (an 8-hour miss would reveal UTC being used for the sentence).
        wall = (datetime.now(ZoneInfo(self.cfg.timezone)) + timedelta(days=2)).replace(microsecond=0)
        sentence = wall.strftime("%Y-%m-%d %H:%M:%S")
        (self.bin / "reset").write_text(sentence)
        self.mode("limit-reset")
        status = self.workers.wait(self.started(), 60)
        self.assertEqual(status["failure"]["kind"], "exhausted")
        expected = datetime.strptime(sentence, "%Y-%m-%d %H:%M:%S") \
            .replace(tzinfo=ZoneInfo(self.cfg.timezone)).timestamp()
        self.assertEqual(status["failure"]["reset_at"], expected)

    def test_worker_launch_argv_keeps_the_pi_bin_spelling(self):
        # s5-pi-managed-install scope 5: worker launches keep using pi_bin —
        # the PATH spelling that reaches the self-managed launcher on the
        # host. The resolver reads the install (version, layout, package) but
        # never rewrites worker argv: argv[0] stays exactly the configured
        # spelling and the flags are unchanged.
        call_id = self.started()
        status = self.workers.wait(call_id, 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        run = self.runs(call_id)[0]
        self.assertEqual(run["argv"][0], str(self.bin / "pi"))
        flags = set(run["argv"])
        for expected in ("--provider", "--model", "--thinking", "--mode", "--print",
                         "--no-skills", "--no-prompt-templates", "--no-themes",
                         "--no-context-files", "--no-approve"):
            self.assertIn(expected, flags)
        # Nothing of the maintenance identity leaks in: worker launches are
        # the ordinary tool-running argv.
        self.assertNotIn("--no-builtin-tools", flags)

    def test_a_dropped_connection_continues_the_same_conversation(self):
        self.mode("drop-once")
        self.configure(worker_resume_delays=[1])
        call_id = self.started()
        status = self.workers.wait(call_id, 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertEqual([retry["error"] for retry in status["retries"]], ["Connection error."])
        first, second = self.runs(call_id)
        self.assertIn("--session-dir", first["argv"])
        self.assertEqual(second["argv"][second["argv"].index("--session") + 1], status["session"])
        self.assertIn("The connection to the model dropped (Connection error.)", second["prompt"])
        self.assertIn("worker_call_retrying", self.events())
        for name in ("partial.txt", "greeting.txt"):  # work from both runs
            self.assertIn(name, status["changed"])
        shown = self.workers.show(call_id, trace=10)
        self.assertIn("retry 1: after Connection error.", shown)
        self.assertIn("- write: partial.txt -> written", shown)

    def test_retries_end_when_the_delays_run_out(self):
        self.mode("drop-always")
        self.configure(worker_resume_delays=[1])
        status = self.workers.wait(self.started(), 60)
        self.assertEqual((status["state"], status["failure"]["kind"]), ("failed", "transient"))
        self.assertEqual(len(status["retries"]), 1)

    def test_stop_while_waiting_to_continue(self):
        self.mode("drop-always")
        self.configure(worker_resume_delays=[60])
        call_id = self.started()
        for _ in range(100):
            if self.workers.status(call_id).get("retry_at"):
                break
            time.sleep(0.1)
        self.assertIn("waiting to continue the conversation", self.workers.show(call_id))
        began = time.monotonic()
        self.workers.stop(call_id)
        self.assertEqual(self.workers.wait(call_id, 10)["state"], "stopped")
        self.assertLess(time.monotonic() - began, 5)

    def test_resume_continues_an_ended_call_with_the_managers_note(self):
        first = self.started()
        self.assertEqual(self.workers.wait(first, 60)["state"], "finished")
        result = self.workers.resume(first, "Also add a farewell")
        self.assertEqual((result["status"], result["resumed_from"]), ("started", first))
        second = result["call_id"]
        self.assertEqual(self.workers.wait(second, 60)["state"], "finished")
        run = self.runs(second)[-1]
        self.assertEqual(run["argv"][run["argv"].index("--fork") + 1], str(self.workers.session_file(first)))
        self.assertEqual(run["argv"][run["argv"].index("--session-dir") + 1], str(self.workers.session_dir(second)))
        self.assertIn("ended: finished", run["prompt"])
        self.assertIn("Your manager says: Also add a farewell", run["prompt"])
        self.assertNotIn("ASSIGNMENT DATA", run["prompt"])
        self.assertIn("You are a delegated worker", self.workers.session_file(second).read_text())
        self.assertIn(f"resumed from: {first} (finished)", self.workers.show(second))

    def test_pi_resume_with_empty_tools_preserves_the_original_selection(self):
        first = self.started(tools=["read"])
        self.assertEqual(self.workers.wait(first, 60)["state"], "finished")
        resumed = self.workers.resume(first, tools=[])
        self.assertEqual(resumed["status"], "started", resumed)
        self.assertEqual(self.workers.wait(resumed["call_id"], 60)["state"], "finished")
        _, spec, _ = self.workers.read(resumed["call_id"])
        self.assertEqual(spec["tools"], ["read"])

    def test_resume_needs_an_ended_call_with_a_conversation(self):
        self.mode("sleep")
        call_id = self.started()
        for _ in range(100):
            if self.workers.session_file(call_id):
                break
            time.sleep(0.1)
        with self.assertRaisesRegex(ValueError, "still running"):
            self.workers.resume(call_id)
        self.workers.stop(call_id)
        self.assertEqual(self.workers.wait(call_id, 30)["state"], "stopped")
        shutil.rmtree(self.workers.session_dir(call_id))
        with self.assertRaisesRegex(ValueError, "kept no conversation"):
            self.workers.resume(call_id)

    def test_a_hung_tool_is_shown_and_stop_ends_everything(self):
        self.mode("stubborn")
        self.workers.cfg.tool_attention_seconds = 1
        call_id = self.started()
        pid_file = self.workers.scratch(call_id) / "child.pid"
        for _ in range(100):
            activity = self.workers.status(call_id).get("activity") or {}
            if pid_file.exists() and activity.get("running"):
                break
            time.sleep(0.1)
        time.sleep(1.1)
        activity = self.workers.status(call_id)["activity"]
        self.assertEqual([tool["target"] for tool in activity["running"]], ["python3 -m unittest discover"])
        self.assertIn("bash has run for", activity["attention"])
        self.assertIn("bash: python3 -m unittest discover -> (running", self.workers.show(call_id, trace=3))

        child = int(pid_file.read_text())
        self.assertTrue(self.workers.stop(call_id)["signalled"])
        self.assertEqual(self.workers.wait(call_id, 30)["state"], "stopped")
        for _ in range(50):
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("The command Pi started outlived the stopped call")
        self.assertIn("-> (unfinished)", self.workers.show(call_id, trace=3))
        self.assertNotIn("activity", self.workers.status(call_id))

    def test_a_runner_that_dies_is_reported_lost(self):
        self.mode("sleep")
        call_id = self.started()
        for _ in range(100):
            status = self.workers.status(call_id)
            if status.get("worker_pid"):
                break
            time.sleep(0.1)
        os.kill(status["pid"], signal.SIGKILL)
        os.killpg(status["worker_pid"], signal.SIGKILL)
        time.sleep(0.5)
        status = self.workers.wait(call_id, 10)
        self.assertEqual(status["state"], "lost")
        self.assertEqual(status["failure"]["kind"], "lost")

    def test_install_runs_only_validated_names_outside_jobs(self):
        recorder = self.bin / "installer"
        record = self.root / "installed.txt"
        recorder.write_text(f"#!/bin/sh\necho \"$@\" > {record}\n")
        recorder.chmod(0o755)
        self.cfg.tool_install_command = [str(recorder)]
        result = install_tool(self.cfg, self.store, "agent-manager-missing-tool", "some-pkg")
        self.assertFalse(result["installed"])
        self.assertEqual(record.read_text().strip(), "some-pkg")
        self.assertTrue(install_tool(self.cfg, self.store, "git", None)["already_present"])
        with self.assertRaises(ValueError):
            install_tool(self.cfg, self.store, "bad;name", None)
        os.environ["AGENT_MANAGER_JOB"] = "abc"
        try:
            with self.assertRaises(ValueError):
                install_tool(self.cfg, self.store, "agent-manager-missing-tool", "some-pkg")
        finally:
            os.environ.pop("AGENT_MANAGER_JOB")

    def test_cli_round_trip(self):
        # Stages travel as files in the folder's drafts directory, as agent hosts write them.
        stage = self.repo / ".trypulacion" / "stages" / "1-greeting.json"
        stage.parent.mkdir(parents=True)
        stage.write_text(json.dumps(STAGE))

        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
            return code, out.getvalue()

        code, out = run("worker", "start", "--folder", str(self.repo), "--stage", str(stage), "--tools", "read,bash")
        self.assertEqual(code, 0)
        call_id = json.loads(out)["call_id"]
        code, out = run("worker", "wait", call_id, "--timeout", "60")
        waited = json.loads(out)
        self.assertEqual((code, waited["state"]), (0, "finished"))
        self.assertNotIn(".trypulacion", waited["changed"])
        self.assertNotIn(".trypulacion", git(self.repo, "status", "--porcelain"))
        code, out = run("worker", "show", call_id)
        self.assertIn("Created greeting", out)
        (self.repo / "manager-fix.txt").write_text("fixed by the manager\n")
        code, out = run("worker", "diff", call_id, "--stat")
        self.assertIn("manager-fix.txt", out)
        self.assertNotIn("greeting.txt", out)
        code, out = run("worker", "resume", call_id, "--note", "Check it once more")
        self.assertEqual((code, json.loads(out)["resumed_from"]), (0, call_id))
        resumed = json.loads(out)["call_id"]
        self.assertEqual(run("worker", "wait", resumed, "--timeout", "60")[0], 0)
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q")
        before = os.getcwd()
        os.chdir(self.repo)
        try:
            listed = [row["call_id"] for row in json.loads(run("worker", "list")[1])]
            self.assertEqual(listed, [resumed, call_id])  # this repository, newest first
            self.assertEqual(json.loads(run("worker", "list", "--folder", str(other))[1]), [])
            self.assertEqual(len(json.loads(run("worker", "list", "--all")[1])), 2)
        finally:
            os.chdir(before)
        code, out = run("worker", "start", "--folder", str(self.repo), "--stage", str(stage),
                        "--requires", "agent-manager-missing-tool")
        self.assertEqual((code, json.loads(out)["status"]), (3, "needs_install"))
        # Never depend on (or invoke) the workstation's authenticated model CLIs.
        self.configure(claude_bin=str(self.bin / "missing-claude"), codex_bin=str(self.bin / "missing-codex"))
        self.assertEqual(run("submit", "x", "--repo", str(self.repo))[0], 1)

    def test_manager_profile_accepts_the_configured_worker(self):
        # Item 8b: the fixed-worker check went. Any model id and effort load —
        # the wake greeting must target the configured worker, which is the
        # old rule following the effective one.
        Config(profile="manager", supervisor={"provider": "claude", "model": "any-model", "effort": "low"}).save(
            self.root / "c.json")
        self.assertEqual(Config.load(self.root / "c.json").profile, "manager")
        self.assertEqual(Config.load(self.root / "c.json").worker_model, "glm-5.3")
        for model, effort in (("other", "high"), ("glm-5.3-flash", "max")):
            Config(profile="manager", worker_model=model, worker_effort=effort,
                   wake_probe_model=model).save(self.root / "c.json")
            cfg = Config.load(self.root / "c.json")
            self.assertEqual((cfg.worker_model, cfg.worker_effort), (model, effort))
        for model in ("other", "glm-5.3-flash"):
            # A wake greeting left pointing at the old worker refuses.
            Config(profile="manager", worker_model=model).save(self.root / "c.json")
            with self.assertRaises(ValueError):
                Config.load(self.root / "c.json")


class WorkerPruneTests(FolderTestCase):
    """Pruning works purely on git refs, so it needs no sandbox-exec."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager").save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def snapshot(self, call_id, ref="base"):
        folder = Folder(self.repo)
        return folder.snapshot(f"{REF_PREFIX}/{call_id}/{ref}", f"{call_id} {ref}",
                               self.store.root / "scratch" / call_id)

    def record(self, call_id, state, created_at):
        """A call this runtime knows about, as start() would have written it."""
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(self.repo), "stage": {"title": "prune me"},
             "created_at": created_at}))
        self.workers.write_status(call_dir, state=state, created_at=created_at)

    def backdate(self, ref, days):
        stamp = f"{int(time.time()) - days * 86400} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        commit = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree, "-m", "old"],
                                check=True, text=True, capture_output=True, env=env).stdout.strip()
        git(self.repo, "update-ref", ref, commit)

    def refs(self):
        return git(self.repo, "for-each-ref", "--format=%(refname)").splitlines()

    def test_default_scratch_is_outside_every_repository(self):
        # HOME pinned so the real home's cache folders (either name) never
        # decide the default: neither exists here, so the new name applies.
        with mock.patch.dict(os.environ, {"HOME": str(self.root / "home")}):
            self.assertEqual(self.workers.scratch("abc"),
                             self.root / "home" / "Library" / "Caches" / "trypulacion" / "scratch" / "abc")

    def test_dry_run_deletes_nothing(self):
        self.snapshot("aaaaaaaaaaaa")
        result = self.workers.prune(self.repo, older_than_days=0, dry_run=True)
        self.assertEqual(result, {"repository": str(self.repo), "dry_run": True,
                                  "pruned": ["aaaaaaaaaaaa"], "kept": [], "refs_deleted": 0})
        self.assertIn(f"{REF_PREFIX}/aaaaaaaaaaaa/base", self.refs())

    def test_old_calls_are_pruned_and_only_agent_manager_refs(self):
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "tag", "v1")
        git(self.repo, "branch", "keep")
        self.record("aaaaaaaaaaaa", "finished", created_at=time.time() - 8 * 86400)
        self.snapshot("aaaaaaaaaaaa", "base")
        self.snapshot("aaaaaaaaaaaa", "after")
        self.snapshot("bbbbbbbbbbbb", "base")  # no runtime record, so it ages by its ref date
        result = self.workers.prune(self.repo, older_than_days=0)
        self.assertEqual(result, {"repository": str(self.repo), "dry_run": False,
                                  "pruned": ["aaaaaaaaaaaa", "bbbbbbbbbbbb"], "kept": [], "refs_deleted": 3})
        self.assertEqual([ref for ref in self.refs() if ref.startswith(f"{REF_PREFIX}/")], [])
        self.assertEqual(self.refs(), ["refs/heads/keep", "refs/heads/main", "refs/tags/v1"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        # Call records in the runtime are never deleted.
        self.assertTrue((self.store.root / "calls" / "aaaaaaaaaaaa" / "call.json").exists())

    def test_a_running_call_is_kept(self):
        self.record("cccccccccccc", "running", created_at=time.time() - 8 * 86400)
        self.snapshot("cccccccccccc", "base")
        self.snapshot("dddddddddddd", "base")
        self.workers.status = lambda call_id: {"state": "running" if call_id == "cccccccccccc" else "finished"}
        result = self.workers.prune(self.repo, older_than_days=0)
        self.assertEqual(result["pruned"], ["dddddddddddd"])
        self.assertEqual(result["kept"], ["cccccccccccc"])
        self.assertIn(f"{REF_PREFIX}/cccccccccccc/base", self.refs())

    def test_age_falls_back_to_the_ref_date_without_a_call_record(self):
        self.backdate(f"{REF_PREFIX}/eeeeeeeeeeee/base", days=10)
        self.snapshot("ffffffffffff", "base")  # fresh ref, no runtime record
        self.record("999999999999", "finished", created_at=time.time() - 10 * 86400)
        self.snapshot("999999999999", "base")
        result = self.workers.prune(self.repo, older_than_days=7)
        self.assertEqual(result["pruned"], ["999999999999", "eeeeeeeeeeee"])
        self.assertEqual(result["kept"], ["ffffffffffff"])


class WorkerCleanupTests(FolderTestCase):
    """Item 3 (NEXT_UPDATE_PLAN): `cleanup ID...` removes exactly the files
    the given calls declared `intermediate` (restorably, from a pre-cleanup
    snapshot) and those calls' scratch directories. Everything else the calls
    created is listed for the manager, never deleted. Works purely on git
    refs and the filesystem, so it needs no sandbox-exec."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        self.loops = FixLoops(self.workers)
        Folder(self.repo).exclude_drafts()  # as every started call does

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def record(self, call_id, intermediate=(), folder=None, state="finished"):
        """A call this runtime knows about, as start() would have written it:
        its base snapshot is the tree exactly as it stands now."""
        folder = Folder(folder or self.repo)
        base = folder.snapshot(f"{REF_PREFIX}/{call_id}/base", f"trypulacion {call_id} base",
                               self.workers.scratch(call_id))
        report = {"report_version": "2", "role": "implement", "summary": "done",
                  "complete": True, "status": "done", "questions": [], "risks": "none",
                  "checks": [{"command": "true", "passed": True, "evidence": "ok"}]}
        if intermediate:
            report["intermediate"] = [{"path": path, "purpose": f"intermediate {path}"}
                                      for path in intermediate]
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(folder.path), "stage": {"title": "cleanup me"},
             "created_at": time.time(), "base": base}))
        self.workers.write_status(call_dir, state=state, report=json.dumps(report),
                                  created_at=time.time())
        return call_dir

    def refs(self):
        return git(self.repo, "for-each-ref", "--format=%(refname)").splitlines()

    def test_a_declared_new_file_is_deleted_and_restorable(self):
        self.record("aaaaaaaaaaaa")  # the earliest base: only tracked files
        (self.repo / "build.log").write_text("log\n")            # declared intermediate
        (self.repo / "greeting.py").write_text("print('hi')\n")   # undeclared deliverable
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertFalse((self.repo / "build.log").exists())
        self.assertEqual(result["undeclared"], ["greeting.py"])  # reported, never deleted
        self.assertTrue((self.repo / "greeting.py").exists())
        ref = result["pre_cleanup_ref"]
        self.assertEqual(ref, f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-1")
        self.assertIn(ref, self.refs())
        # Restorable until prune: the pre-cleanup snapshot still holds the
        # file's bytes (the documented `git checkout REF -- PATH` runs on the
        # manager's outer host, outside the worker git guard).
        self.assertEqual(git(self.repo, "show", f"{ref}:build.log"), "log")

    def test_agent_manager_content_survives_even_when_git_excludes_nothing(self):
        # The guard must hold by directory NAME, not by leaning on
        # .git/info/exclude hiding the drafts (a repo whose exclude line is
        # missing, or a worktree with its own info dir, still must never
        # cleanup .trypulacion content). DRAFTS carries a trailing slash
        # for the exclude file; a path part never does.
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.write_text("".join(line + "\n" for line in exclude.read_text().splitlines()
                                   if line not in (".trypulacion", ".trypulacion/", ".docs")))
        self.record("aaaaaaaaaaaa")
        stray = self.repo / ".trypulacion" / "stray.txt"
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text("draft\n")
        self.record("bbbbbbbbbbbb", intermediate=[".trypulacion/stray.txt"])
        self.assertIn(".trypulacion/stray.txt",
                      git(self.repo, "ls-files", "--others", "--exclude-standard"))
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(result["deleted"], [])
        self.assertTrue(stray.is_file())
        self.assertNotIn(".trypulacion/stray.txt", result["undeclared"])
        self.assertEqual([entry["path"] for entry in result["skipped"]],
                         [".trypulacion/stray.txt"])
        self.assertIn(".trypulacion", result["skipped"][0]["reason"])

    def test_a_pre_existing_file_listed_as_intermediate_survives(self):
        (self.repo / "shared.log").write_text("old\n")
        self.record("aaaaaaaaaaaa", intermediate=["shared.log"])
        result = self.workers.cleanup(["aaaaaaaaaaaa"])
        self.assertEqual(result["deleted"], [])
        self.assertEqual(result["undeclared"], [])
        self.assertEqual([entry["path"] for entry in result["skipped"]], ["shared.log"])
        self.assertIn("before", result["skipped"][0]["reason"])
        self.assertEqual((self.repo / "shared.log").read_text(), "old\n")

    def test_docs_and_agent_manager_content_survive_even_when_declared(self):
        self.record("aaaaaaaaaaaa")
        docs = self.repo / ".docs" / "reports" / "note.md"
        docs.parent.mkdir(parents=True)
        docs.write_text("report\n")
        drafts = self.repo / ".trypulacion" / "stages" / "1.json"
        drafts.parent.mkdir(parents=True)
        drafts.write_text("{}\n")
        self.record("bbbbbbbbbbbb", intermediate=[".docs/reports/note.md",
                                                  ".trypulacion/stages/1.json"])
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(result["deleted"], [])
        self.assertTrue(docs.is_file() and drafts.is_file())
        self.assertEqual({entry["path"] for entry in result["skipped"]},
                         {".docs/reports/note.md", ".trypulacion/stages/1.json"})

    def test_dry_run_changes_nothing_and_creates_no_ref(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        for call_id in ("aaaaaaaaaaaa", "bbbbbbbbbbbb"):
            self.workers.scratch(call_id).mkdir(parents=True, exist_ok=True)
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"], dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertEqual(result["undeclared"], [])
        self.assertEqual(result["scratch_removed"], ["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertIsNone(result["pre_cleanup_ref"])
        self.assertTrue((self.repo / "build.log").exists())
        self.assertFalse([ref for ref in self.refs() if "pre-cleanup" in ref])
        for call_id in ("aaaaaaaaaaaa", "bbbbbbbbbbbb"):
            self.assertTrue(self.workers.scratch(call_id).is_dir())

    def test_scratch_directories_of_the_given_calls_are_removed(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        self.record("cccccccccccc")  # another call of the same folder, not in the ids
        for call_id in ("aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"):
            self.workers.scratch(call_id).mkdir(parents=True, exist_ok=True)
        result = self.workers.cleanup(["bbbbbbbbbbbb"])
        self.assertEqual(result["scratch_removed"], ["bbbbbbbbbbbb"])
        self.assertFalse(self.workers.scratch("bbbbbbbbbbbb").exists())
        self.assertTrue(self.workers.scratch("cccccccccccc").is_dir())
        self.assertTrue(self.workers.scratch("aaaaaaaaaaaa").is_dir())

    def test_a_running_call_in_the_folder_blocks_cleanup(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        self.record("cccccccccccc")  # an unrelated live call in the same folder
        self.workers.write_status(self.store.root / "calls" / "cccccccccccc", state="running")
        with self.assertRaises(ValueError) as refused:
            self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertIn("cccccccccccc", str(refused.exception))
        self.assertTrue((self.repo / "build.log").exists())
        self.assertNotIn(f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup", self.refs())

    def test_one_of_the_given_calls_running_blocks_cleanup(self):
        self.record("aaaaaaaaaaaa", state="running")
        with self.assertRaises(ValueError) as refused:
            self.workers.cleanup(["aaaaaaaaaaaa"])
        self.assertIn("aaaaaaaaaaaa", str(refused.exception))

    def test_a_running_loop_in_the_folder_blocks_cleanup(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        loop_dir = self.store.root / "loops" / "dddddddddddd"
        loop_dir.mkdir(parents=True)
        (loop_dir / "loop.json").write_text(json.dumps(
            {"loop_id": "dddddddddddd", "folder": str(self.repo), "state": "running",
             "first_call": "bbbbbbbbbbbb", "current_call": "bbbbbbbbbbbb", "rounds": [],
             "driver_pid": None, "created_at": time.time()}))
        with self.assertRaises(ValueError) as refused:
            self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertIn("dddddddddddd", str(refused.exception))
        self.assertTrue((self.repo / "build.log").exists())

    def test_a_loop_id_expands_to_all_its_calls(self):
        self.record("aaaaaaaaaaaa")  # the loop's first call: the earliest base
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])  # resumed implementer
        self.record("cccccccccccc")                                # the review call
        loop_dir = self.store.root / "loops" / "dddddddddddd"
        loop_dir.mkdir(parents=True)
        (loop_dir / "loop.json").write_text(json.dumps(
            {"loop_id": "dddddddddddd", "folder": str(self.repo), "state": "passed",
             "first_call": "aaaaaaaaaaaa", "current_call": "bbbbbbbbbbbb",
             "rounds": [{"round": 1, "implementer_call": "bbbbbbbbbbbb",
                         "review_call": "cccccccccccc"}]}))
        result = self.workers.cleanup(["dddddddddddd"])
        self.assertEqual(result["calls"], ["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertEqual(result["pre_cleanup_ref"], f"{REF_PREFIX}/dddddddddddd/pre-cleanup-1")
        for call_id in result["calls"]:
            self.assertFalse(self.workers.scratch(call_id).exists())

    def test_a_job_id_expands_to_all_its_calls(self):
        self.record("aaaaaaaaaaaa")  # an archived first stage's call
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])  # the current stage
        stages = self.store.root / "stages" / "eeeeeeeeeeee"
        stages.mkdir(parents=True)
        (stages / "001.json").write_text(json.dumps({"worker_calls": ["aaaaaaaaaaaa"]}))
        self.store.save({"id": "eeeeeeeeeeee", "objective": "x", "folder": str(self.repo),
                         "repository": str(self.repo), "status": "completed",
                         "worker_calls": ["bbbbbbbbbbbb"]})
        result = self.workers.cleanup(["eeeeeeeeeeee"])
        self.assertEqual(result["calls"], ["bbbbbbbbbbbb", "aaaaaaaaaaaa"])
        self.assertEqual(result["deleted"], ["build.log"])

    def test_a_call_without_a_report_declares_nothing(self):
        # A loop or job can contain a lost/stopped/failed call that ended
        # without any report; that call simply contributes no intermediate
        # entries — cleanup must keep going, never die on the empty answer.
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        (self.repo / "orphan.log").write_text("orphan\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        stopped = self.record("cccccccccccc")  # stopped before it could report
        (stopped / "status.json").write_text(json.dumps({"state": "stopped",
                                                          "created_at": time.time()}))
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertFalse((self.repo / "build.log").exists())
        self.assertEqual(result["undeclared"], ["orphan.log"])

    def test_two_cleanups_keep_both_pre_cleanup_refs(self):
        # The pre-cleanup ref is the only copy of deleted untracked files,
        # so a second run must never overwrite it: each run takes the next
        # free numbered ref, and both deletions stay restorable.
        self.record("aaaaaaaaaaaa")
        (self.repo / "first.log").write_text("one\n")
        self.record("bbbbbbbbbbbb", intermediate=["first.log"])
        first = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(first["pre_cleanup_ref"], f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-1")
        (self.repo / "second.log").write_text("two\n")
        self.record("cccccccccccc", intermediate=["second.log"])
        second = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"])
        self.assertEqual(second["pre_cleanup_ref"], f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-2")
        refs = {ref for ref in self.refs() if "pre-cleanup" in ref}
        self.assertEqual(refs, {f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-1",
                                f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-2"})
        self.assertEqual(git(self.repo, "show",
                             f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-1:first.log"), "one")
        self.assertEqual(git(self.repo, "show",
                             f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-2:second.log"), "two")

    def test_no_snapshot_is_taken_when_nothing_would_be_deleted(self):
        (self.repo / "shared.log").write_text("old\n")
        self.record("aaaaaaaaaaaa", intermediate=["shared.log"])
        result = self.workers.cleanup(["aaaaaaaaaaaa"])
        self.assertEqual(result["deleted"], [])
        self.assertIsNone(result["pre_cleanup_ref"])
        self.assertFalse([ref for ref in self.refs() if "pre-cleanup" in ref])

    def test_scratch_removal_failure_never_aborts_the_report(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        scratch = self.workers.scratch("bbbbbbbbbbbb")
        locked = scratch / "locked"
        locked.mkdir(parents=True)
        (locked / "keep.txt").write_text("x")
        locked.chmod(0o500)  # no write permission: rmtree cannot empty it
        try:
            result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        finally:
            locked.chmod(0o700)
        self.assertEqual(result["deleted"], ["build.log"])  # the report survived
        self.assertNotIn("bbbbbbbbbbbb", result["scratch_removed"])
        self.assertEqual([entry["path"] for entry in result["skipped"]], [str(scratch)])
        self.assertIn("scratch removal failed", result["skipped"][0]["reason"])
        self.assertIsNotNone(result["pre_cleanup_ref"])

    def test_a_symlinked_scratch_directory_is_never_followed(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        real = self.root / "real-scratch"
        real.mkdir()
        (real / "precious.txt").write_text("keep\n")
        scratch = self.workers.scratch("bbbbbbbbbbbb")
        scratch.rmdir()  # record() created it; replace with a symlink pointing out
        scratch.symlink_to(real)
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertTrue(scratch.is_symlink())
        self.assertEqual((real / "precious.txt").read_text(), "keep\n")
        self.assertEqual([entry["path"] for entry in result["skipped"]], [str(scratch)])
        self.assertIn("symlink", result["skipped"][0]["reason"])

    def test_declared_paths_are_normalised_before_matching(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["./build.log"])
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertFalse((self.repo / "build.log").exists())
        self.assertEqual(result["undeclared"], [])
        self.assertEqual(result["skipped"], [])

    def test_a_concurrent_cleanup_never_moves_an_existing_pre_cleanup_ref(self):
        # The ref number is picked before the ref exists, so a concurrent
        # cleanup can win the very same name: creating the ref must then be
        # create-only (it fails instead of moving the existing ref) and the
        # loser takes the next number. The race is injected at the exact
        # window: the competing ref appears just before this run's snapshot
        # would create it.
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        raced = []
        real_snapshot = Folder.snapshot

        def racing_snapshot(subject, ref, message, scratch, **kwargs):
            if ref and ref.endswith("pre-cleanup-1") and not raced:
                raced.append(ref)  # another cleanup created the same ref first
                git(subject.root, "update-ref", ref, git(subject.root, "rev-parse", "HEAD"))
            return real_snapshot(subject, ref, message, scratch, **kwargs)

        with mock.patch.object(Folder, "snapshot", racing_snapshot):
            result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(raced, [f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-1"])
        self.assertEqual(result["pre_cleanup_ref"], f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-2")
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(git(self.repo, "rev-parse", f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-1"),
                         head)  # the winner's ref was never moved
        self.assertFalse((self.repo / "build.log").exists())
        self.assertEqual(git(self.repo, "show",
                             f"{REF_PREFIX}/aaaaaaaaaaaa/pre-cleanup-2:build.log"), "log")

    def test_a_call_directory_without_a_status_file_declares_nothing(self):
        # start() can crash after writing call.json but before the first
        # status: such a call declares nothing, exactly like a call without
        # a report, instead of aborting the cleanup.
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        unfinished = self.record("cccccccccccc")  # crashed before its first status
        (unfinished / "status.json").unlink()
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"])
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertFalse((self.repo / "build.log").exists())
        self.assertEqual(result["undeclared"], [])

    def test_ids_from_two_folders_are_refused(self):
        other = self.root / "other-repo"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.invalid")
        (other / "README.md").write_text("other\n")
        git(other, "add", ".")
        git(other, "commit", "-qm", "initial")
        self.record("aaaaaaaaaaaa")
        self.record("bbbbbbbbbbbb", folder=other)
        with self.assertRaises(ValueError) as refused:
            self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertIn("same folder", str(refused.exception))

    def test_an_unknown_id_is_refused(self):
        with self.assertRaises(ValueError) as refused:
            self.workers.cleanup(["1234567890ab"])
        self.assertIn("Unknown worker call, loop or job 1234567890ab", str(refused.exception))

    def test_a_declared_symlink_pointing_outside_is_reported_not_followed(self):
        target = self.root / "outside" / "secret.txt"
        target.write_text("secret\n")
        self.record("aaaaaaaaaaaa")
        link = self.repo / "link.log"
        link.symlink_to(target)
        self.record("bbbbbbbbbbbb", intermediate=["link.log"])
        result = self.workers.cleanup(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
        self.assertEqual(result["deleted"], [])
        self.assertEqual([entry["path"] for entry in result["skipped"]], ["link.log"])
        self.assertIn("symlink", result["skipped"][0]["reason"])
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "secret\n")


if __name__ == "__main__":
    unittest.main()
