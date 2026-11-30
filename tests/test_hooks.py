"""Hooks plan Tasks 1-4: the standalone hook script, run exactly as the hosts run
installed hooks.

Task 1 covers the core and SessionStart status, Task 2 the PreToolUse edit
guard, Task 3 the waiting discipline (Claude's polling guard on foreground
`worker wait` and the PostToolUse start reminder), Task 4 the Git write guard
on PreToolUse Bash (both hosts; AM-001 as code, never running Git itself).

The script is copied into a scratch checkout layout (skills/trypulacion/bin
under a root that also holds manager/.runtime) and run exactly as the hosts run
installed hooks: /usr/bin/python3 -I <script> --host HOST EVENT with the hook
JSON on stdin. No environment override points the script at the runtime: it
finds the layout through its own realpath, like the launcher. The subprocesses
run with a scratch HOME (the plan's temporary-home rule), so no user-level git
or host configuration is read or written.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import paths
from agent_harness.folder import Folder
from agent_harness.store import Store
from tests.context_test import hook_env

#: The interpreter the hosts' hook commands run under: the system Python, -I.
SYSTEM_PYTHON = "/usr/bin/python3"
SOURCE = Path(__file__).resolve().parents[1] / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
NO_EDIT_LINE = "Do not edit this repository while a worker call or loop runs."


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


def checkpointed_and_removed_wal(runtime):
    """Leave the store as a writer whose SQLite checkpoints on close does
    (Publish 5: the GitHub runner's python.org build; SQLite 3.54.1): the WAL
    written back into the database, then the -wal and -shm files deleted.
    This host's 3.54.0 writer leaves them behind, which is why the hook's
    claim read only ever failed on the clean runner."""
    store = Path(runtime) / "state.sqlite3"
    db = sqlite3.connect(store)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    for suffix in ("-wal", "-shm"):
        store.with_name(store.name + suffix).unlink(missing_ok=True)
    return store


class HookTestCase(unittest.TestCase):
    """A scratch checkout layout plus a repository that uses the harness."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        # The checkout layout the launcher expects: <root>/skills/trypulacion/bin
        # next to <root>/manager/.runtime.
        self.checkout = self.root / "checkout"
        bin_dir = self.checkout / "skills" / "trypulacion" / "bin"
        bin_dir.mkdir(parents=True)
        self.script = bin_dir / "trypulacion-hook"
        shutil.copy2(SOURCE, self.script)
        self.launcher = bin_dir / "trypulacion"
        self.runtime = self.checkout / "manager" / ".runtime"
        # Item 7b: the checkout is the profile only while manager/config.json
        # exists (agent_harness.paths' checkout branch), so the fixture writes
        # one — a profile whose manager_cache_refresh_seconds key is missing,
        # which teaches the 3480 default exactly as before.
        (self.checkout / "manager").mkdir(parents=True, exist_ok=True)
        (self.checkout / "manager" / "config.json").write_text("{}\n")
        (self.runtime / "locks").mkdir(parents=True)
        (self.runtime / "calls").mkdir()
        # A repository that uses the harness.
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / ".trypulacion").mkdir()
        # A non-git directory and a git repository that never used the harness.
        self.plain_dir = self.root / "plain"
        self.plain_dir.mkdir()
        self.other_repo = self.root / "other"
        self.other_repo.mkdir()
        git(self.other_repo, "init", "-q")
        # The plan's temporary home: hook subprocesses see this, never the user's.
        self.home = self.root / "home"
        self.home.mkdir()
        # A fake running worker call, as the detached runner leaves it: the
        # lock file names the holder, status.json says running with a live pid.
        self.call_id = "abc123def456"
        self.write_call(self.call_id, state="running", runner_pid=os.getpid())
        self.hold(self.call_id)

    def tearDown(self):
        self.tmp.cleanup()

    # -- fixtures ----------------------------------------------------------

    def write_call(self, call_id, title="Probe", **status):
        """A call directory as the runner writes it (call.json + status.json)."""
        call_dir = self.runtime / "calls" / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"id": call_id, "folder": str(self.repo), "created_at": time.time(),
             "stage": {"title": title}}))
        (call_dir / "status.json").write_text(
            json.dumps({"created_at": time.time(), **status}, indent=2) + "\n")

    def write_loop(self, loop_id, **record):
        """A loop record as the loop driver writes it (loops/<id>/loop.json)."""
        loop_dir = self.runtime / "loops" / loop_id
        loop_dir.mkdir(parents=True)
        (loop_dir / "loop.json").write_text(json.dumps(
            {"loop_id": loop_id, "folder": str(self.repo), "rounds_allowed": 3,
             "rounds_used": 0, "current_call": None, "state": "running",
             "driver_pid": None, "stop_requested": False, "started_at": time.time(),
             **record}))

    def hold(self, holder):
        """The lock file Folder.lock writes for a call holder of this repo."""
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        self.lock_file = self.runtime / "locks" / f"{key}.lock"
        self.lock_file.write_text(json.dumps(
            {"holder": holder, "repository": str(self.repo), "since": time.time()}))

    def seed_call(self, runtime, call_id, state="running"):
        """A running call plus its lock under any profile's state root (item
        7b), as write_call and hold do for the checkout runtime."""
        call_dir = Path(runtime) / "calls" / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"id": call_id, "folder": str(self.repo), "created_at": time.time(),
             "stage": {"title": "Probe"}}))
        (call_dir / "status.json").write_text(json.dumps(
            {"created_at": time.time(), "state": state, "runner_pid": os.getpid()},
            indent=2) + "\n")
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        lock = Path(runtime) / "locks" / f"{key}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(json.dumps(
            {"holder": call_id, "repository": str(self.repo), "since": time.time()}))

    def run_hook(self, host, event, payload=None, stdin=None, env_extra=None):
        """Run the script exactly as the hosts do; return (code, stdout, seconds).

        `env_extra` names profile-resolution variables (TRYPULACION_HOME,
        XDG_CONFIG_HOME, XDG_STATE_HOME) for the item 7b tests: a None value
        clears the variable, anything else pins it."""
        payload = {} if payload is None else payload
        started = time.monotonic()
        env = hook_env(self.home)
        for name, value in (env_extra or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = str(value)
        proc = subprocess.run(
            [SYSTEM_PYTHON, "-I", str(self.script), "--host", host, event],
            input=stdin if stdin is not None else json.dumps(payload),
            text=True, capture_output=True, timeout=60,
            cwd=payload.get("cwd", str(self.root)),
            env=env)
        return proc.returncode, proc.stdout, time.monotonic() - started

    def dead_pid(self):
        dead = subprocess.Popen(["/bin/sleep", "0"])
        dead.wait()  # reap it: a zombie still answers os.kill(pid, 0)
        return dead.pid

    def context(self, host, **payload):
        code, out, _ = self.run_hook(host, "SessionStart", {"cwd": str(self.repo), **payload})
        self.assertEqual(code, 0)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "SessionStart")
        return hook["additionalContext"]


# -- SessionStart status ----------------------------------------------------

class SessionStartTests(HookTestCase):
    def test_session_start_reports_running_call(self):
        context = self.context("claude", source="startup")
        self.assertIn(self.call_id, context)
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 3480 --show",
                      context)
        self.assertIn("run_in_background", context)
        self.assertIn(NO_EDIT_LINE, context)

    def test_session_start_codex_wait_wording(self):
        context = self.context("codex", source="startup")
        self.assertIn("--timeout 7200 --show", context)
        # The coalesced waiting policy (docs/plans/specs/
        # s5-coalesced-waiting.md): one bounded functions.exec cell owns the
        # single worker-wait process and loops over tools.write_stdin inside,
        # so empty polls never return the manager to the model; a notify
        # heartbeat every 45000 ms keeps progress visible through the
        # setTimeout helper (a cell helper, not a nested tools function —
        # there is no setInterval), the timer is cleared in finally, every
        # nonempty output and the real exit/error survive, and if the outer
        # cell still yields the host's functions.wait re-waits that same
        # cell_id — one session, one cell, one wait process, unchanged exit
        # semantics and normal interruption.
        self.assertIn("keep waiting on that same running shell session", context)
        self.assertIn("Coalesced Codex waiting", context)
        self.assertIn("context.md", context)
        self.assertIn("one functions.exec cell", context)
        self.assertIn('// @exec: {"yield_time_ms": 600000}', context)
        self.assertIn("first-line", context)
        self.assertIn("when that interface is available", context)
        self.assertIn('tools.write_stdin({session_id, chars: "", yield_time_ms: 60000})',
                      context)
        self.assertIn("that same session_id", context)
        self.assertIn("notify heartbeat every 45000 ms", context)
        self.assertIn("setTimeout helper", context)
        self.assertIn("not a nested tools function", context)
        self.assertIn("no setInterval", context)
        self.assertIn("clearTimeout in finally", context)
        self.assertIn("preserve every nonempty output and the real exit/error", context)
        self.assertIn("never start a second cell or wait process", context)
        self.assertIn("no arbitrary sleep hides completion", context)
        self.assertIn("if the outer cell still yields", context)
        self.assertIn("host's own tool functions.wait", context)
        self.assertIn("functions.wait({cell_id, yield_time_ms: 60000})", context)
        self.assertIn("that same cell_id", context)
        self.assertIn("completion or new output may return sooner", context)
        self.assertIn("keep normal interruption", context)
        self.assertIn("start the next wait only after it exits 2", context)
        self.assertNotIn("run_in_background", context)
        self.assertNotIn("tools.notify", context)

    def test_session_start_silent_when_idle(self):
        self.lock_file.unlink()
        self.assertEqual(self.run_hook("claude", "SessionStart", {"cwd": str(self.repo)})[:2],
                         (0, ""))

    def test_dead_runner_is_not_active(self):  # Review Focus 1
        self.write_call(self.call_id, state="running", runner_pid=self.dead_pid())
        self.assertEqual(self.run_hook("claude", "SessionStart", {"cwd": str(self.repo)})[:2],
                         (0, ""))

    def test_live_runner_pid_with_dead_model_pid_is_active(self):
        # issue 026: a crashed model process (pid) must not hide the live runner;
        # either live process keeps the call active.
        self.write_call(self.call_id, state="running", pid=self.dead_pid(),
                        runner_pid=os.getpid())
        self.assertIn(self.call_id, self.context("claude"))

    def test_live_model_pid_with_dead_runner_pid_is_active(self):
        # issue 026, the reverse: the runner died but the model process lives.
        self.write_call(self.call_id, state="running", pid=os.getpid(),
                        runner_pid=self.dead_pid())
        self.assertIn(self.call_id, self.context("claude"))

    def test_starting_call_without_pid_is_active_while_young(self):
        self.lock_file.unlink()
        self.hold("bbb222333444")
        self.write_call("bbb222333444", state="starting")
        self.assertIn("bbb222333444", self.context("claude"))

    def test_starting_call_without_pid_is_not_active_when_old(self):
        self.write_call(self.call_id, state="starting", created_at=time.time() - 60)
        self.assertEqual(self.run_hook("claude", "SessionStart", {"cwd": str(self.repo)})[:2],
                         (0, ""))

    def test_lock_key_matches_folder_for_odd_paths(self):  # Review Focus 2
        odd = self.root / "Application Support" / "réso"
        odd.mkdir(parents=True)
        git(odd, "init", "-q")
        (odd / ".trypulacion").mkdir()
        self.write_call("abc", title="Odd paths", state="running", runner_pid=os.getpid())
        # The lock is written by the real Folder.lock for that repository.
        fd = Folder(odd).lock(self.runtime / "locks", "abc")
        try:
            alias = self.root / "alias"
            alias.symlink_to(self.root)  # reach the repo through a symlinked parent
            reached = alias / "Application Support" / "réso"
            code, out, _ = self.run_hook("claude", "SessionStart", {"cwd": str(reached)})
            self.assertEqual(code, 0)
            context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("abc", context)
        finally:
            os.close(fd)

    def test_silent_outside_harness_repos(self):  # Review Focus 4
        for cwd in (self.plain_dir, self.other_repo):
            code, out, seconds = self.run_hook("codex", "SessionStart", {"cwd": str(cwd)})
            self.assertEqual((code, out), (0, ""))
            self.assertLess(seconds, 1.0)

    def test_headless_claim_reported(self):
        self.lock_file.unlink()
        store = Store(self.runtime)
        ident = "ccc333444555"
        store.save({"id": ident, "status": "running", "objective": "Fix the flaky tests",
                    "folder": str(self.repo), "repository": str(self.repo)})
        store.set_claim(self.repo, ident)
        store.db.close()
        context = self.context("claude")
        self.assertIn(ident, context)
        self.assertIn("Fix the flaky tests", context)

    def test_headless_claim_reported_from_a_fully_checkpointed_store(self):
        # Publish 5 (the GitHub runner): a writer whose SQLite checkpoints
        # on close leaves a WAL-mode store with no -wal file, and SQLite
        # 3.54.0 cannot open that read-only — the hook stayed silent. The
        # claim is still reported, the store is never written, and nothing
        # beyond SQLite's own transient -wal/-shm appears beside it.
        self.lock_file.unlink()
        store = Store(self.runtime)
        ident = "ccc333444777"
        store.save({"id": ident, "status": "running", "objective": "Fix the flaky tests",
                    "folder": str(self.repo), "repository": str(self.repo)})
        store.set_claim(self.repo, ident)
        store.db.close()
        store_path = checkpointed_and_removed_wal(self.runtime)
        self.assertEqual([path.name for path in self.runtime.iterdir() if path.is_file()],
                         ["state.sqlite3"])
        before = store_path.read_bytes()
        context = self.context("claude")
        self.assertIn(ident, context)
        self.assertIn("Fix the flaky tests", context)
        self.assertEqual(store_path.read_bytes(), before, "the hook never writes the store")
        self.assertLessEqual({path.name for path in self.runtime.iterdir() if path.is_file()},
                             {"state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"})

    def test_headless_claim_objective_truncated(self):
        self.lock_file.unlink()
        store = Store(self.runtime)
        ident = "ddd444555666"
        store.save({"id": ident, "status": "queued", "objective": "O" * 200,
                    "folder": str(self.repo), "repository": str(self.repo)})
        store.set_claim(self.repo, ident)
        store.db.close()
        context = self.context("claude")
        self.assertIn("O" * 80, context)
        self.assertNotIn("O" * 81, context)

    def test_running_loop_reported(self):
        self.lock_file.unlink()  # a loop between calls holds no lock
        self.write_loop("eee555666777", state="running", driver_pid=os.getpid(),
                        current_call=self.call_id, rounds_used=1)
        context = self.context("claude")
        self.assertIn("eee555666777", context)
        self.assertIn(self.call_id, context)  # the current call stays descriptive
        # issue 026: the wait command waits for the whole loop, not just the call.
        self.assertIn(f"worker wait eee555666777 --timeout 3480 --show", context)

    def test_loop_between_calls_still_waits_on_the_loop(self):
        # issue 026: between calls (current_call null) the loop wait remains.
        self.lock_file.unlink()
        self.write_loop("eee555666777", state="running", driver_pid=os.getpid(),
                        current_call=None, rounds_used=1)
        context = self.context("claude")
        self.assertIn(f"worker wait eee555666777 --timeout 3480 --show", context)
        self.assertIn(NO_EDIT_LINE, context)

    def test_loop_with_dead_driver_is_not_running(self):
        self.lock_file.unlink()
        self.write_loop("fff666777888", state="running", driver_pid=self.dead_pid(),
                        current_call=self.call_id, rounds_used=1)
        self.assertEqual(self.run_hook("claude", "SessionStart", {"cwd": str(self.repo)})[:2],
                         (0, ""))

    # -- fail open ---------------------------------------------------------

    def test_bad_stdin_fails_open(self):
        self.assertEqual(self.run_hook("claude", "SessionStart", stdin="not json")[:2], (0, ""))

    def test_runs_on_system_python(self):
        # Every run_hook call already executes /usr/bin/python3 -I; one more
        # proof that the script works there, not just under the dev Python.
        self.assertTrue(Path(SYSTEM_PYTHON).exists())
        code, _, _ = self.run_hook("claude", "SessionStart", {"cwd": str(self.repo)})
        self.assertEqual(code, 0)


# -- PreToolUse edit guard --------------------------------------------------

class EditGuardTests(HookTestCase):
    def test_two_busy_worktrees_are_guarded_independently(self):
        git(self.repo, "config", "gc.auto", "0")
        git(self.repo, "config", "maintenance.auto", "false")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "commit", "--allow-empty", "-qm", "base")
        first, second = self.root / "first", self.root / "second"
        git(self.repo, "worktree", "add", "--detach", str(first))
        git(self.repo, "worktree", "add", "--detach", str(second))
        for tree, ident in ((first, "111111111111"), (second, "222222222222")):
            self.write_call(ident, state="running", runner_pid=os.getpid())
            call_file = self.runtime / "calls" / ident / "call.json"
            call = json.loads(call_file.read_text())
            call["folder"] = str(tree)
            call_file.write_text(json.dumps(call))
            key = hashlib.sha256(str(tree).encode()).hexdigest()[:16]
            (self.runtime / "locks" / f"{key}.lock").write_text(json.dumps(
                {"holder": ident, "repository": str(tree), "since": time.time()}))
        for tree, ident in ((first, "111111111111"), (second, "222222222222")):
            decision = self.denial("claude", "Edit", {"file_path": str(tree / "a.py")}, tree)
            self.assertEqual(decision["permissionDecision"], "deny")
            self.assertIn(ident, decision["permissionDecisionReason"])

    def test_jcode_pre_tool_stdin_and_environment_are_adapted(self):
        proc = subprocess.run([SYSTEM_PYTHON, "-I", str(self.script), "--host", "jcode", "PreToolUse"],
                              input=json.dumps({"file_path": "src/app.py", "content": "x"}),
                              text=True, capture_output=True, timeout=60, cwd=self.repo,
                              env=dict(hook_env(self.home), JCODE_HOOK_TOOL_NAME="write", JCODE_HOOK_CWD=str(self.repo)))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("worker call", proc.stderr)
        allowed = subprocess.run([SYSTEM_PYTHON, "-I", str(self.script), "--host", "jcode", "PreToolUse"],
                                 input=json.dumps({"file_path": ".trypulacion/draft.md", "content": "x"}),
                                 text=True, capture_output=True, timeout=60, cwd=self.repo,
                                 env=dict(hook_env(self.home), JCODE_HOOK_TOOL_NAME="write", JCODE_HOOK_CWD=str(self.repo)))
        self.assertEqual(allowed.returncode, 0)

    def test_jcode_apply_patch_uses_patch_text_field(self):
        hook = self.denial("jcode", "apply_patch", {"patch_text": "*** Begin Patch\n*** Update File: src/app.py\n@@\n-x\n+y\n*** End Patch"}, self.repo)
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertEqual(self.edit("jcode", "apply_patch", {"patch_text": "*** Begin Patch\n*** Add File: .trypulacion/draft.md\n+x\n*** End Patch"}, self.repo), (0, ""))

    def test_pi_extension_decision_blocks_code_and_allows_draft(self):
        from agent_harness.hook_install import _pi_extension
        extension = self.root / "extension.mjs"
        extension.write_text(_pi_extension(self.script))
        code = 'const {decision} = await import(process.argv[1]); console.log(JSON.stringify([decision({toolName:"edit",input:{path:"src/app.py"}},process.argv[2]),decision({toolName:"write",input:{path:".trypulacion/draft.md"}},process.argv[2])]));'
        proc = subprocess.run(["node", "--input-type=module", "-e", code, extension.as_uri(), str(self.repo)],
                              text=True, capture_output=True, timeout=60, cwd=self.repo,
                              env=hook_env(self.home))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        results = json.loads(proc.stdout)
        self.assertTrue(results[0]["block"])
        self.assertIsNone(results[1])

    def test_pi_and_jcode_edit_tools_obey_active_call_guard(self):
        for host in ("pi", "jcode"):
            with self.subTest(host=host):
                denied = self.denial(host, "edit", {"path": "src/app.py", "file_path": "src/app.py"}, self.repo)
                self.assertEqual(denied["permissionDecision"], "deny")
                allowed = self.edit(host, "write", {"path": ".trypulacion/draft.md", "file_path": ".trypulacion/draft.md"}, self.repo)
                self.assertEqual(allowed, (0, ""))

    def test_lowercase_edit_remains_unrecognised_for_existing_hosts(self):
        for host in ("claude", "codex"):
            self.assertEqual(self.edit(host, "edit", {"file_path": "src/app.py"}, self.repo), (0, ""))
    """Hooks plan Task 2: edits are denied where a call or loop is active.

    The setUp fixture already holds the repository lock with a running call
    (self.call_id); tests that want an idle repository unlink self.lock_file.
    """

    def edit(self, host, tool_name, tool_input, cwd):
        """Run the guard; return (code, stdout) for one edit tool call."""
        return self.run_hook(host, "PreToolUse",
                             {"cwd": str(cwd), "tool_name": tool_name,
                              "tool_input": tool_input})[:2]

    def denial(self, host, tool_name, tool_input, cwd):
        """The parsed hookSpecificOutput of an expected denial."""
        code, out = self.edit(host, tool_name, tool_input, cwd)
        self.assertEqual(code, 0)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "PreToolUse")
        self.assertNotIn("additionalContext", hook)  # no PreToolUse context ever
        return hook

    def test_claude_edit_denied_during_call(self):
        out = json.loads(self.run_hook("claude", "PreToolUse", {"cwd": str(self.repo), "tool_name": "Edit",
            "tool_input": {"file_path": f"{self.repo}/a.py"}})[1])["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn(f"worker stop {self.call_id}", out["permissionDecisionReason"])
        self.assertNotIn("additionalContext", out)

    def test_deny_reason_names_call_and_gives_wait_and_stop(self):
        out = self.denial("claude", "Edit", {"file_path": f"{self.repo}/a.py"}, self.repo)
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn(self.call_id, out["permissionDecisionReason"])
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 3480 --show",
                      out["permissionDecisionReason"])
        self.assertIn(f"{self.launcher} worker stop {self.call_id}",
                      out["permissionDecisionReason"])

    def test_drafts_allowed_during_call(self):
        target = f"{self.repo}/.trypulacion/stages/hooks-2-draft.md"
        self.assertEqual(self.edit("claude", "Write", {"file_path": target}, self.repo),
                         (0, ""))

    def test_edit_allowed_when_idle(self):
        self.lock_file.unlink()
        self.assertEqual(self.edit("claude", "Edit", {"file_path": f"{self.repo}/a.py"},
                                   self.repo), (0, ""))

    def test_edit_outside_repo_allowed(self):
        for cwd, target in ((self.plain_dir, f"{self.plain_dir}/note.txt"),
                            (self.other_repo, f"{self.other_repo}/b.py")):
            self.assertEqual(self.edit("claude", "Edit", {"file_path": target}, cwd),
                             (0, ""))

    def test_codex_patch_paths(self):  # Review Focus 5
        patch = ("*** Begin Patch\n*** Update File: other/b.py\n*** Move to: "
                 + f"{self.repo}/c.py\n*** End Patch\n")
        out = self.run_hook("codex", "PreToolUse", {"cwd": str(self.root), "tool_name": "apply_patch",
                                                    "tool_input": {"input": patch}})[1]
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_every_patch_marker_is_checked(self):
        # One busy target per marker, cwd outside any repository: a marker
        # whose path were missed would leave nothing to deny.
        for line in (f"*** Add File: {self.repo}/a.py\n",
                     f"*** Update File: {self.repo}/b.py\n",
                     f"*** Delete File: {self.repo}/c.py\n",
                     f"*** Move to: {self.repo}/d.py\n"):
            patch = "*** Begin Patch\n" + line + "*** End Patch\n"
            with self.subTest(line=line.strip()):
                out = self.denial("codex", "apply_patch", {"input": patch},
                                  self.plain_dir)
                self.assertEqual(out["permissionDecision"], "deny")

    def test_cwd_not_used_when_patch_has_targets(self):
        patch = f"*** Begin Patch\n*** Update File: {self.plain_dir}/b.py\n*** End Patch\n"
        self.assertEqual(self.edit("codex", "apply_patch", {"input": patch}, self.repo),
                         (0, ""))  # cwd is busy; only the patch paths count

    def test_relative_patch_path_resolves_against_cwd(self):
        patch = "*** Begin Patch\n*** Update File: a.py\n*** End Patch\n"
        out = self.denial("codex", "apply_patch", {"input": patch}, self.repo)
        self.assertEqual(out["permissionDecision"], "deny")

    def test_patch_text_from_patch_and_command_keys(self):
        patch = f"*** Begin Patch\n*** Update File: {self.repo}/a.py\n*** End Patch\n"
        for key in ("patch", "command"):
            with self.subTest(key=key):
                out = self.denial("codex", "apply_patch", {key: patch}, self.root)
                self.assertEqual(out["permissionDecision"], "deny")

    def test_edit_denied_during_running_loop_between_calls(self):
        self.lock_file.unlink()  # a loop between calls holds no lock
        self.write_loop("eee555666777", state="running", driver_pid=os.getpid(),
                        current_call=None, rounds_used=1)
        out = self.denial("claude", "Edit", {"file_path": f"{self.repo}/a.py"}, self.repo)
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("worker stop eee555666777", out["permissionDecisionReason"])
        self.assertIn(f"{self.launcher} worker wait eee555666777 --timeout 3480 --show",
                      out["permissionDecisionReason"])

    def test_edit_allowed_after_runner_died(self):  # Review Focus 1 for the guard
        self.write_call(self.call_id, state="running", runner_pid=self.dead_pid())
        self.assertEqual(self.edit("claude", "Edit", {"file_path": f"{self.repo}/a.py"},
                                   self.repo), (0, ""))

    def test_codex_edit_and_write_tool_names_matched(self):
        for name in ("Edit", "Write"):
            with self.subTest(tool_name=name):
                out = self.denial("codex", name, {"file_path": f"{self.repo}/a.py"},
                                  self.repo)
                self.assertEqual(out["permissionDecision"], "deny")

    def test_multiedit_and_notebookedit_checked(self):
        out = self.denial("claude", "MultiEdit",
                          {"file_path": f"{self.repo}/a.py", "edits": []}, self.repo)
        self.assertEqual(out["permissionDecision"], "deny")
        out = self.denial("claude", "NotebookEdit",
                          {"notebook_path": f"{self.repo}/n.ipynb"}, self.repo)
        self.assertEqual(out["permissionDecision"], "deny")

    def test_no_path_found_uses_cwd(self):
        out = self.denial("claude", "Edit", {}, self.repo)
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertEqual(self.edit("claude", "Write", {}, self.plain_dir), (0, ""))

    def test_draft_exemption_compares_path_components(self):
        for target in (f"{self.repo}/.trypulacion-x/stages/d.md",
                       f"{self.repo}/sub/.trypulacion/d.md"):
            with self.subTest(target=target):
                out = self.denial("claude", "Edit", {"file_path": target}, self.repo)
                self.assertEqual(out["permissionDecision"], "deny")

    def test_codex_draft_patch_allowed(self):
        patch = (f"*** Begin Patch\n"
                 f"*** Update File: {self.repo}/.trypulacion/stages/d.md\n"
                 f"*** Move to: {self.repo}/.trypulacion/feedback.md\n"
                 f"*** End Patch\n")
        self.assertEqual(self.edit("codex", "apply_patch", {"input": patch},
                                   self.plain_dir), (0, ""))

    def test_other_tools_not_guarded(self):
        for name in ("Read", "Bash", "Grep"):
            with self.subTest(tool_name=name):
                self.assertEqual(
                    self.edit("claude", name,
                              {"file_path": f"{self.repo}/a.py", "command": "echo hi"},
                              self.repo), (0, ""))


# -- PreToolUse wait guard (hooks plan Task 3) ------------------------------

class WaitGuardTests(HookTestCase):
    """Hooks plan Task 3: no foreground polling of `worker wait` (Claude only).

    One background wait with the configured cache-refresh timeout (item 1:
    3480 by default, the profile's manager_cache_refresh_seconds) and --show
    covers the whole call; a
    --timeout of 5 seconds or less stays allowed as a quick status peek.
    Codex's single long-lived wait is never denied (Decision 7 wording).
    """

    def bash(self, host, tool_name, tool_input, cwd=None):
        """Run the guard; return (code, stdout) for one Bash-shaped call."""
        return self.run_hook(host, "PreToolUse",
                             {"cwd": str(cwd or self.repo), "tool_name": tool_name,
                              "tool_input": tool_input})[:2]

    def deny_reason(self, host, tool_name, tool_input, cwd=None):
        """The deny reason of an expected polling-wait denial."""
        code, out = self.bash(host, tool_name, tool_input, cwd)
        self.assertEqual(code, 0)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "PreToolUse")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertNotIn("additionalContext", hook)  # no PreToolUse context ever
        return hook["permissionDecisionReason"]

    def test_claude_foreground_wait_denied(self):
        reason = self.deny_reason("claude", "Bash",
                                  {"command": f"{self.launcher} worker wait abc --timeout 25"})
        self.assertIn("--timeout 3480 --show", reason)
        self.assertIn("run_in_background", reason)

    def test_reason_repeats_the_command_as_one_background_wait(self):
        reason = self.deny_reason("claude", "Bash",
                                  {"command": f"{self.launcher} worker wait abc --timeout 25"})
        self.assertIn(f"{self.launcher} worker wait abc --timeout 3480 --show", reason)
        self.assertIn("You are notified when it ends.", reason)
        self.assertNotIn("--timeout 25", reason)

    def test_missing_timeout_is_polling(self):
        reason = self.deny_reason("claude", "Bash",
                                  {"command": f"{self.launcher} worker wait abc"})
        self.assertIn("--timeout 3480 --show", reason)

    def test_equals_timeout_form(self):
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": f"{self.launcher} worker wait abc --timeout=25"}))
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f"{self.launcher} worker wait abc --timeout=5"}),
                         (0, ""))

    def test_timeout_over_five_denied(self):
        self.deny_reason("claude", "Bash",
                         {"command": f"{self.launcher} worker wait abc --timeout 6"})

    def test_quick_peek_allowed(self):
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f"{self.launcher} worker wait abc --timeout 5"}),
                         (0, ""))

    def test_claude_background_wait_allowed(self):
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f"{self.launcher} worker wait abc --timeout 25",
                                    "run_in_background": True}),
                         (0, ""))

    def test_run_in_background_false_still_denied(self):
        self.deny_reason("claude", "Bash",
                         {"command": f"{self.launcher} worker wait abc --timeout 25",
                          "run_in_background": False})

    def test_the_background_exemption_is_scoped_per_tool(self):
        # Task 6b review carry-over: Bash's exemption field is run_in_background
        # ONLY. A Bash payload whose `background` is true — Context Mode's own
        # field name — is still a foreground poll and is denied.
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": f"{self.launcher} worker wait abc --timeout 25",
                                        "background": True}))
        # Dually, Bash's field name exempts nothing on Context Mode's runners
        # (their schema carries `background`, not run_in_background).
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "mcp__plugin_context-mode_context-mode__ctx_execute",
                                       {"language": "bash",
                                        "code": f"{self.launcher} worker wait abc --timeout 25",
                                        "run_in_background": True}))

    def test_repeated_timeout_last_value_denied(self):
        # argparse keeps the last repeated option: 5 then 7200 is a long wait.
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": f"{self.launcher} worker wait abc --timeout 5 --timeout 7200"}))

    def test_repeated_timeout_last_quick_peek_allowed(self):
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f"{self.launcher} worker wait abc --timeout 7200 --timeout 5"}),
                         (0, ""))

    def test_repeated_equals_timeout_last_value_wins(self):
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": f"{self.launcher} worker wait abc --timeout=5 --timeout=7200"}))
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f"{self.launcher} worker wait abc --timeout=7200 --timeout=5"}),
                         (0, ""))

    def test_mixed_repeated_timeout_forms_last_value_wins(self):
        for command, denied in (
                (f"{self.launcher} worker wait abc --timeout=5 --timeout 7200", True),
                (f"{self.launcher} worker wait abc --timeout 5 --timeout=7200", True),
                (f"{self.launcher} worker wait abc --timeout=7200 --timeout 5", False),
                (f"{self.launcher} worker wait abc --timeout 7200 --timeout=5", False)):
            with self.subTest(command=command):
                if denied:
                    self.assertIn("--timeout 3480 --show",
                                  self.deny_reason("claude", "Bash", {"command": command}))
                else:
                    self.assertEqual(self.bash("claude", "Bash", {"command": command}), (0, ""))

    def test_quoted_quick_peek_allowed(self):
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f'{self.launcher} worker wait abc --timeout "5"'}),
                         (0, ""))

    def test_quoted_long_timeout_denied(self):
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": f'{self.launcher} worker wait abc --timeout "25"'}))

    def test_unbalanced_quotes_fail_open(self):
        self.assertEqual(self.bash("claude", "Bash",
                                   {"command": f'{self.launcher} worker wait abc --timeout "25'}),
                         (0, ""))

    def test_codex_wait_never_denied(self):
        self.assertEqual(self.bash("codex", "Bash",
                                   {"command": f"{self.launcher} worker wait abc --timeout 25"}),
                         (0, ""))

    def test_word_agent_manager_alone_matches(self):
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": "trypulacion worker wait abc --timeout 25"}))

    def test_global_options_before_worker_still_match(self):
        self.assertIn("--timeout 3480 --show",
                      self.deny_reason("claude", "Bash",
                                       {"command": "trypulacion --home /tmp/profile worker wait abc --timeout 25"}))

    def test_plain_shell_wait_not_matched(self):
        self.assertEqual(self.bash("claude", "Bash", {"command": "sleep 25 && echo worker"}),
                         (0, ""))

    def test_other_worker_commands_allowed_in_foreground(self):
        for command in (f"{self.launcher} worker start --stage s.json",
                        f"{self.launcher} worker show {self.call_id}",
                        f"{self.launcher} worker stop {self.call_id}",
                        "grep -r 'worker wait' docs"):
            with self.subTest(command=command):
                self.assertEqual(self.bash("claude", "Bash", {"command": command}), (0, ""))

    def test_only_the_bash_tool_is_guarded(self):
        command = f"{self.launcher} worker wait abc --timeout 25"
        self.assertEqual(self.bash("claude", "Read", {"command": command}), (0, ""))

    def test_wait_guard_silent_outside_harness_repos(self):  # Review Focus 4
        for cwd in (self.plain_dir, self.other_repo):
            with self.subTest(cwd=cwd):
                self.assertEqual(
                    self.bash("claude", "Bash",
                              {"command": f"{self.launcher} worker wait abc --timeout 25"},
                              cwd=cwd),
                    (0, ""))


# -- PostToolUse start reminder (hooks plan Task 3) -------------------------

class StartReminderTests(HookTestCase):
    """Hooks plan Task 3: after a call or loop starts, remind how to wait once.

    The reminder is Task 1's single-wait instruction (wait_line) for the id
    the CLI reported; a loop start reports both call_id and loop_id, and the
    loop id is preferred because the wait covers the whole loop (issue 026).
    """

    def post(self, host, command, response, cwd=None):
        """Run the reminder; return (code, stdout) for one finished Bash call."""
        return self.run_hook(host, "PostToolUse",
                             {"cwd": str(cwd or self.repo), "tool_name": "Bash",
                              "tool_input": {"command": command},
                              "tool_response": response})[:2]

    def reminder(self, host, command, response, cwd=None):
        """The additionalContext of an expected start reminder."""
        code, out = self.post(host, command, response, cwd)
        self.assertEqual(code, 0)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "PostToolUse")
        return hook["additionalContext"]

    def test_start_reminder(self):
        context = self.reminder(
            "codex", f"{self.launcher} worker start --stage s.json",
            {"stdout": '{"status": "started", "call_id": "abc123def456"}'})
        self.assertIn("abc123def456", context)
        self.assertIn(f"{self.launcher} worker wait abc123def456 --timeout 7200 --show",
                      context)

    def test_refused_start_no_reminder(self):
        self.assertEqual(
            self.post("codex", f"{self.launcher} worker start --stage s.json",
                      {"stdout": json.dumps({"status": "folder_busy", "holder": {}})}),
            (0, ""))

    def test_reminder_uses_the_hosts_single_wait_wording(self):
        started = json.dumps({"status": "started", "call_id": "abc123def456"}, indent=2)
        context = self.reminder("claude", f"{self.launcher} worker start --stage s.json",
                                {"stdout": started})
        self.assertIn("run_in_background", context)
        context = self.reminder("codex", f"{self.launcher} worker start --stage s.json",
                                {"stdout": started})
        self.assertIn("keep waiting on that same running shell session", context)
        self.assertIn('// @exec: {"yield_time_ms": 600000}', context)
        self.assertIn("notify heartbeat every 45000 ms", context)
        self.assertIn("functions.wait({cell_id, yield_time_ms: 60000})", context)
        self.assertIn("context.md", context)
        self.assertNotIn("run_in_background", context)

    def test_loop_id_preferred_over_call_id(self):
        response = {"stdout": json.dumps(
            {"status": "started", "call_id": "aaa111222333", "folder": str(self.repo),
             "loop_id": "bbb222333444"}, indent=2)}
        context = self.reminder(
            "claude", f"{self.launcher} worker start --stage s.json --fix-rounds 2",
            response)
        self.assertIn("worker wait bbb222333444 --timeout 3480 --show", context)
        self.assertNotIn("worker wait aaa111222333", context)

    def test_resume_and_review_also_remind(self):
        response = {"stdout": json.dumps({"status": "started", "call_id": "ccc333444555"})}
        for command in (f"{self.launcher} worker resume {self.call_id} --note go",
                        f"{self.launcher} worker review {self.call_id} --spec r.json"):
            with self.subTest(command=command):
                self.assertIn("ccc333444555", self.reminder("claude", command, response))

    def test_plain_string_response(self):
        context = self.reminder(
            "claude", "trypulacion worker start --stage s.json",
            '{"status": "started", "call_id": "ddd444555666"}')
        self.assertIn("ddd444555666", context)

    def test_output_key_response(self):
        context = self.reminder(
            "claude", f"{self.launcher} worker start --stage s.json",
            {"output": '{"status": "started", "call_id": "eee555666777"}'})
        self.assertIn("eee555666777", context)

    def test_first_json_object_after_prose(self):
        context = self.reminder(
            "claude", f"{self.launcher} worker start --stage s.json",
            {"stdout": 'Starting the call now.\n{"status": "started", "call_id": "fff666777888"}\n'})
        self.assertIn("fff666777888", context)

    def test_started_without_id_is_silent(self):
        self.assertEqual(
            self.post("claude", f"{self.launcher} worker start --stage s.json",
                      {"stdout": '{"status": "started"}'}),
            (0, ""))

    def test_other_commands_never_remind(self):
        response = {"stdout": '{"status": "started", "call_id": "abc123def456"}'}
        for command in (f"{self.launcher} worker show {self.call_id}",
                        f"{self.launcher} worker wait {self.call_id} --timeout 7200",
                        f"{self.launcher} worker stop {self.call_id}",
                        "echo hi"):
            with self.subTest(command=command):
                self.assertEqual(self.post("claude", command, response), (0, ""))

    def test_compact_json_started_reminds(self):
        context = self.reminder(
            "claude", f"{self.launcher} worker start --stage s.json",
            {"stdout": '{"status":"started","call_id":"ggg777888999"}'})
        self.assertIn("ggg777888999", context)
        self.assertIn(f"{self.launcher} worker wait ggg777888999 --timeout 3480 --show", context)

    def test_first_object_refused_stays_silent_even_with_later_started_example(self):
        # A refused start reports its own call id first; a later "started"
        # example in the text must not produce a wait reminder for it.
        stdout = ('{"status": "folder_busy", "call_id": "not-started"}\n'
                  'Example of a later line: {"status": "started", "call_id": "would-be-wrong"}\n')
        self.assertEqual(
            self.post("claude", f"{self.launcher} worker start --stage s.json",
                      {"stdout": stdout}),
            (0, ""))

    def test_reminder_silent_outside_harness_repos(self):  # Review Focus 4
        response = {"stdout": '{"status": "started", "call_id": "abc123def456"}'}
        for cwd in (self.plain_dir, self.other_repo):
            with self.subTest(cwd=cwd):
                self.assertEqual(
                    self.post("claude", f"{self.launcher} worker start --stage s.json",
                              response, cwd=cwd),
                    (0, ""))


# -- Claude cache-refresh wait (NEXT_UPDATE_PLAN item 1) --------------------

class CacheRefreshWaitTests(HookTestCase):
    """Item 1: a Claude Code manager's one background wait ends before its
    1-hour prompt cache expires, so every Claude wait the hook teaches or
    corrects to uses the profile's `manager_cache_refresh_seconds` — read
    from the resolved profile's config.json with the standard library only —
    with 7200 when the key is null and the 3480 default when the file or key
    is missing or unreadable. Codex keeps 7200 exactly as before, and a
    Claude background wait at the configured timeout is allowed unchanged.
    """

    def write_profile(self, value, **fields):
        (self.checkout / "manager" / "config.json").write_text(json.dumps(
            {"manager_cache_refresh_seconds": value, **fields}))

    def test_missing_profile_teaches_the_default(self):
        # Item 7b: with the checkout's config.json gone the resolution moves
        # to the user home, so the running call must live under the XDG state
        # root to be reported at all; no resolvable profile anywhere (the
        # scratch HOME and XDG roots hold no config.json) still teaches the
        # default.
        (self.checkout / "manager" / "config.json").unlink()
        state = self.root / "xdg-state" / "trypulacion"
        self.seed_call(state, self.call_id)
        code, out, _ = self.run_hook(
            "claude", "SessionStart", {"cwd": str(self.repo), "source": "startup"},
            env_extra={"XDG_CONFIG_HOME": self.root / "xdg-config",
                       "XDG_STATE_HOME": self.root / "xdg-state"})
        self.assertEqual(code, 0)
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 3480 --show",
                      json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_unreadable_profile_teaches_the_default(self):
        (self.checkout / "manager" / "config.json").write_text("{not json")
        self.assertIn("--timeout 3480 --show", self.context("claude"))

    def test_profile_value_teaches_that_value(self):
        self.write_profile(1800)
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 1800 --show",
                      self.context("claude"))

    def test_invalid_values_fall_back_to_the_default(self):
        # The config.py contract: a whole number of seconds of at least 60;
        # a bool, a float and an under-range value never reach a taught wait.
        for bad in (True, 1800.5, 30):
            with self.subTest(bad=bad):
                self.write_profile(bad)
                self.assertIn("--timeout 3480 --show", self.context("claude"))

    def test_values_past_the_call_deadline_are_taught(self):
        # No upper bound (review 6a63b776c8ec): a refresh longer than the
        # call deadline is harmless — the wait simply ends with the call —
        # and call_timeout_seconds is not part of the judgement at all.
        self.write_profile(7201)
        self.assertIn("--timeout 7201 --show", self.context("claude"))
        self.write_profile(3601, call_timeout_seconds=3600)
        self.assertIn("--timeout 3601 --show", self.context("claude"))

    def test_null_profile_keeps_the_plain_wait(self):
        self.write_profile(None)
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 7200 --show",
                      self.context("claude"))

    def test_codex_keeps_7200_whatever_the_profile(self):
        self.write_profile(1800)
        context = self.context("codex")
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 7200 --show",
                      context)
        self.assertNotIn("--timeout 1800", context)

    def test_polling_denial_corrects_to_the_configured_value(self):
        self.write_profile(1800)
        code, out = self.run_hook("claude", "PreToolUse",
                                  {"cwd": str(self.repo), "tool_name": "Bash",
                                   "tool_input": {"command":
                                                   f"{self.launcher} worker wait abc --timeout 25"}})[:2]
        self.assertEqual(code, 0)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn(f"{self.launcher} worker wait abc --timeout 1800 --show",
                      hook["permissionDecisionReason"])

    def test_background_wait_at_the_configured_timeout_is_allowed(self):
        self.write_profile(1800)
        self.assertEqual(
            self.run_hook("claude", "PreToolUse",
                          {"cwd": str(self.repo), "tool_name": "Bash",
                           "tool_input": {"command":
                                           f"{self.launcher} worker wait abc --timeout 1800 --show",
                                           "run_in_background": True}})[:2],
            (0, ""))


# -- Profile resolution (item 7b: the hook follows the launcher) -----------

class HookProfileResolutionTests(HookTestCase):
    """Item 7b: the hook resolves the profile directory and its runtime
    state exactly as agent_harness.paths does — TRYPULACION_HOME first,
    then this checkout's manager/ while it holds a config.json, otherwise
    the user's ~/.config/trypulacion/ with state under
    ~/.local/state/trypulacion/ — so the guards, the SessionStart status,
    the enrollment markers and the prompt spool always watch the same
    profile the launcher's commands operate on (the OCR review's finding:
    a hook pinned to the checkout goes blind to a profile chosen by
    TRYPULACION_HOME or the user-home fallback). The parity is asserted
    against paths.resolve_profile_location itself, so the two resolvers
    cannot drift apart again. Every run pins HOME and the XDG variables at
    temporary folders and clears TRYPULACION_HOME unless a test sets it.
    """

    SESSION = "sess-7b-1"

    def enroll(self, runtime):
        """The enrollment marker of self.repo under `runtime`'s state root."""
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        marker = Path(runtime) / "context" / "enrolled" / f"{key}.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"session_id": self.SESSION}))

    def resolved_state(self, env_extra):
        """The state root agent_harness.paths resolves for the same
        environment the hook subprocess will see."""
        values = hook_env(self.home)
        for name, value in env_extra.items():
            if value is not None:
                values[name] = str(value)
        with mock.patch.dict(os.environ, values, clear=True):
            os.environ.pop("TRYPULACION_HOME", None)
            if env_extra.get("TRYPULACION_HOME"):
                os.environ["TRYPULACION_HOME"] = str(env_extra["TRYPULACION_HOME"])
            with mock.patch.object(paths, "checkout_root", lambda: self.checkout):
                location = paths.resolve_profile_location()
            return paths.state_root(location.home)

    def captured_spool(self, env_extra, checkout_config=True):
        """Run one UserPromptSubmit and return the spool file it appended to
        (None when nothing was captured), with the enrollment marker seeded
        under every candidate root so the location, not the marker, decides."""
        if not checkout_config:
            (self.checkout / "manager" / "config.json").unlink()
        candidates = [self.runtime]
        if env_extra.get("TRYPULACION_HOME"):
            candidates.append(Path(env_extra["TRYPULACION_HOME"]) / ".runtime")
        if not checkout_config:
            candidates.append(self.root / "xdg-state" / "trypulacion")
        for runtime in candidates:
            self.enroll(runtime)
        code, out, _ = self.run_hook(
            "claude", "UserPromptSubmit",
            {"cwd": str(self.repo), "session_id": "host-7b", "prompt": "fix the cursor logic"},
            env_extra=env_extra)
        self.assertEqual(code, 0, out)
        self.assertEqual(out, "")  # capture is silent by design
        for runtime in candidates:
            spool = Path(runtime) / "context" / "spool" / (self.SESSION + ".jsonl")
            if spool.is_file():
                return spool
        return None

    def test_ambient_profile_does_not_override_fixture(self):
        with mock.patch.dict(os.environ, {"TRYPULACION_HOME": str(self.root / "ambient")}):
            spool = self.captured_spool({})
        self.assertEqual(spool, self.runtime / "context" / "spool" / (self.SESSION + ".jsonl"))

    def test_relative_xdg_roots_use_home_defaults(self):
        (self.checkout / "manager" / "config.json").unlink()
        runtime = self.home / ".local" / "state" / "trypulacion"
        self.enroll(runtime)
        code, out, _ = self.run_hook(
            "claude", "UserPromptSubmit",
            {"cwd": str(self.repo), "session_id": "host-7b", "prompt": "fix the cursor"},
            env_extra={"XDG_CONFIG_HOME": "relative-config", "XDG_STATE_HOME": "relative-state"})
        self.assertEqual((code, out), (0, ""))
        self.assertTrue((runtime / "context" / "spool" / (self.SESSION + ".jsonl")).is_file())

    def test_the_checkout_profile_is_the_default(self):
        spool = self.captured_spool({"TRYPULACION_HOME": None,
                                    "XDG_CONFIG_HOME": self.root / "xdg-config",
                                    "XDG_STATE_HOME": self.root / "xdg-state"})
        expected = self.resolved_state({"TRYPULACION_HOME": None,
                                        "XDG_CONFIG_HOME": self.root / "xdg-config",
                                        "XDG_STATE_HOME": self.root / "xdg-state"})
        self.assertEqual(spool, expected / "context" / "spool" / (self.SESSION + ".jsonl"))

    def test_agent_manager_home_points_the_hook_at_that_profile(self):
        profile = self.root / "env-profile"
        profile.mkdir()
        spool = self.captured_spool({"TRYPULACION_HOME": profile})
        expected = self.resolved_state({"TRYPULACION_HOME": profile})
        self.assertEqual(spool, expected / "context" / "spool" / (self.SESSION + ".jsonl"))
        self.assertEqual(spool, profile / ".runtime" / "context" / "spool" / (self.SESSION + ".jsonl"))

    def test_an_empty_agent_manager_home_is_unset(self):
        profile = self.root / "env-profile"
        profile.mkdir()
        spool = self.captured_spool({"TRYPULACION_HOME": ""})
        self.assertEqual(spool, self.runtime / "context" / "spool" / (self.SESSION + ".jsonl"))

    def test_the_user_home_fallback_without_a_checkout_profile(self):
        spool = self.captured_spool({"TRYPULACION_HOME": None,
                                    "XDG_CONFIG_HOME": self.root / "xdg-config",
                                    "XDG_STATE_HOME": self.root / "xdg-state"},
                                   checkout_config=False)
        expected = self.resolved_state({"TRYPULACION_HOME": None,
                                        "XDG_CONFIG_HOME": self.root / "xdg-config",
                                        "XDG_STATE_HOME": self.root / "xdg-state"})
        self.assertEqual(expected, self.root / "xdg-state" / "trypulacion")
        self.assertEqual(spool, expected / "context" / "spool" / (self.SESSION + ".jsonl"))
        # Only the seeded enrollment marker exists under the checkout runtime:
        # no spool line ever landed there.
        self.assertFalse((self.runtime / "context" / "spool").exists())

    def test_the_user_home_profile_supplies_the_wait_bound(self):
        (self.checkout / "manager" / "config.json").unlink()
        config = self.root / "xdg-config" / "trypulacion"
        config.mkdir(parents=True)
        (config / "config.json").write_text(json.dumps({"manager_cache_refresh_seconds": 1800}))
        state = self.root / "xdg-state" / "trypulacion"
        self.seed_call(state, self.call_id)
        code, out, _ = self.run_hook(
            "claude", "SessionStart", {"cwd": str(self.repo), "source": "startup"},
            env_extra={"XDG_CONFIG_HOME": self.root / "xdg-config",
                       "XDG_STATE_HOME": self.root / "xdg-state"})
        self.assertEqual(code, 0)
        self.assertIn(f"{self.launcher} worker wait {self.call_id} --timeout 1800 --show",
                      json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_the_edit_guard_watches_the_resolved_profile(self):
        # The checkout runtime holds setUp's running call; while the resolved
        # profile is an idle TRYPULACION_HOME one, that checkout call must
        # NOT deny edits (the desynchronisation the review found), and a
        # running call under the resolved profile must.
        profile = self.root / "env-profile"
        profile.mkdir()
        env = {"TRYPULACION_HOME": profile}
        edit = {"cwd": str(self.repo), "tool_name": "Edit",
                "tool_input": {"file_path": str(self.repo / "main.py"), "new_string": "x"}}
        code, out, _ = self.run_hook("claude", "PreToolUse", edit, env_extra=env)
        self.assertEqual((code, out), (0, ""))
        self.seed_call(profile / ".runtime", "env1122334455")
        code, out, _ = self.run_hook("claude", "PreToolUse", edit, env_extra=env)
        self.assertEqual(code, 0)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("env1122334455", hook["permissionDecisionReason"])
        self.assertNotIn(self.call_id, hook["permissionDecisionReason"])

    def test_session_start_reports_the_resolved_profiles_call(self):
        profile = self.root / "env-profile"
        profile.mkdir()
        self.seed_call(profile / ".runtime", "env1122334455")
        code, out, _ = self.run_hook("claude", "SessionStart",
                                    {"cwd": str(self.repo), "source": "startup"},
                                    env_extra={"TRYPULACION_HOME": profile})
        self.assertEqual(code, 0)
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("env1122334455", context)
        self.assertNotIn(self.call_id, context)


# -- PreToolUse Git write guard (hooks plan Task 4) -------------------------

class GitGuardTests(HookTestCase):
    """Hooks plan Task 4: refuse accidental Git writes in harness repositories.

    The manager must not change repository history or the working tree
    unless the user asked (AM-001); the guard splits the command on shell
    separators, finds each part's git subcommand and checks the denied
    table. `AGENT_MANAGER_GIT_OK=1 ` at the very start of the command is the
    explicit opt-in. An anti-accident rail, not a security control: the
    guard never runs any Git command and no test executes a real Git write.
    """

    CASES = [("git commit -m x", True), ("git -C sub push origin main", True),
             ("git stash", True),
             ("git stash list", False), ("git status && git diff", False),
             ("git branch -D old", True),
             ("git branch", False), ("git tag -l", False), ("git tag v1", True),
             ("echo hi; git reset --hard", True),
             ("AGENT_MANAGER_GIT_OK=1 git commit -m x", False),
             ("/usr/bin/git checkout -- a.py", True),
             ("grep -r 'git commit' docs", False), ("git log --oneline", False)]

    def bash(self, host, tool_name, tool_input, cwd=None):
        """Run the guard; return (code, stdout) for one Bash-shaped call."""
        return self.run_hook(host, "PreToolUse",
                             {"cwd": str(cwd or self.repo), "tool_name": tool_name,
                              "tool_input": tool_input})[:2]

    def is_denied(self, host, tool_name, tool_input, cwd=None):
        """Whether PreToolUse denies this tool call."""
        code, out = self.bash(host, tool_name, tool_input, cwd)
        self.assertEqual(code, 0)
        if not out:
            return False
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "PreToolUse")
        return hook.get("permissionDecision") == "deny"

    def test_git_guard_table(self):
        for command, denied in self.CASES:
            with self.subTest(command=command):
                self.assertEqual(
                    self.is_denied("claude", "Bash", {"command": command}), denied)

    def test_git_guard_off_in_repos_without_harness(self):
        for cwd in (self.plain_dir, self.other_repo):
            with self.subTest(cwd=cwd):
                self.assertEqual(
                    self.bash("claude", "Bash", {"command": "git commit -m x"}, cwd=cwd),
                    (0, ""))

    def test_git_guard_denies_on_both_hosts(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                self.assertTrue(
                    self.is_denied(host, "Bash", {"command": "git push origin main"}))

    def test_deny_envelope_names_the_write_and_the_opt_in(self):
        code, out = self.bash("claude", "Bash", {"command": "git commit -m x"})
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "PreToolUse")
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertNotIn("additionalContext", hook)  # no PreToolUse context ever
        reason = hook["permissionDecisionReason"]
        self.assertIn("commit", reason)
        self.assertIn("AGENT_MANAGER_GIT_OK=1", reason)
        self.assertIn("current conversation", reason)

    def test_override_must_start_the_whole_command(self):
        # The opt-in is a command prefix exactly: mid-command it does not apply.
        self.assertTrue(self.is_denied(
            "claude", "Bash",
            {"command": "cd sub && AGENT_MANAGER_GIT_OK=1 git commit -m x"}))

    def test_git_global_options_are_skipped(self):
        for command, denied in (("git -C sub commit -m x", True),
                                ("git -c user.name=x push", True),
                                ("git --git-dir=.git push origin main", True),
                                ("git --work-tree=wt commit -m x", True),
                                ("git --no-pager push", True),
                                ("git --no-pager status", False),
                                ("git -C sub log --oneline", False)):
            with self.subTest(command=command):
                self.assertEqual(self.is_denied("claude", "Bash", {"command": command}),
                                 denied)

    def test_git_global_value_options_space_form(self):
        # 032 Finding 1: `--git-dir X` and `--work-tree X` (space form, valid
        # git syntax) take a value like `-C X`, so the write after them is
        # judged by its subcommand instead of hiding behind the option name.
        for command, denied in (("git --git-dir .git push origin main", True),
                                ("git --work-tree wt commit -m x", True),
                                ("git --git-dir .git status", False),
                                ("git --work-tree wt log --oneline", False)):
            with self.subTest(command=command):
                self.assertEqual(self.is_denied("claude", "Bash", {"command": command}),
                                 denied)

    def test_unquoted_mention_of_a_git_write_is_denied(self):
        # 032 Finding 3: the git token matches anywhere in a part, so an
        # unquoted mention like `echo git commit` is denied too -- the
        # conservative direction, pinned so the heuristic stays intentional.
        self.assertTrue(self.is_denied("claude", "Bash", {"command": "echo git commit"}))

    def test_stash_show_allowed_but_stash_writes_denied(self):
        for command, denied in (("git stash", True), ("git stash list", False),
                                ("git stash show", False), ("git stash show -p", False),
                                ("git stash pop", True), ("git stash push -m x", True)):
            with self.subTest(command=command):
                self.assertEqual(self.is_denied("claude", "Bash", {"command": command}),
                                 denied)

    def test_worktree_writes_denied(self):
        for command, denied in (("git worktree add ../x", True),
                                ("git worktree remove ../x", True),
                                ("git worktree prune", True),
                                ("git worktree list", False)):
            with self.subTest(command=command):
                self.assertEqual(self.is_denied("claude", "Bash", {"command": command}),
                                 denied)

    def test_branch_write_flags_denied(self):
        for flag in ("-d", "-D", "-m", "-M", "-f", "--delete"):
            with self.subTest(flag=flag):
                self.assertTrue(self.is_denied(
                    "claude", "Bash", {"command": f"git branch {flag} old"}))
        self.assertFalse(self.is_denied("claude", "Bash",
                                        {"command": "git branch topic"}))
        self.assertFalse(self.is_denied("claude", "Bash",
                                        {"command": "git branch --show-current"}))

    def test_tag_rules(self):
        for command, denied in (("git tag -l", False), ("git tag --list", False),
                                ("git tag", False), ("git tag v1", True),
                                ("git tag -a v1 -m x", True),
                                ("git tag -l 'v*'", True)):
            with self.subTest(command=command):
                self.assertEqual(self.is_denied("claude", "Bash", {"command": command}),
                                 denied)

    def test_every_denied_subcommand(self):
        for sub in ("commit", "push", "reset", "clean", "rebase", "merge",
                    "cherry-pick", "revert", "am", "checkout", "switch",
                    "restore", "pull", "update-ref"):
            with self.subTest(sub=sub):
                self.assertTrue(self.is_denied("claude", "Bash",
                                               {"command": f"git {sub}"}))

    def test_separators_newlines_and_pipes(self):
        for command, denied in (("git status\ngit push", True),
                                ("echo a | git push", True),
                                ("git fetch || git pull", True),
                                ("git status && git push", True),
                                ("git status; git diff", False),
                                ("git status | head -5", False)):
            with self.subTest(command=command):
                self.assertEqual(self.is_denied("claude", "Bash", {"command": command}),
                                 denied)

    def test_unbalanced_quotes_fall_back_to_whitespace_splitting(self):
        self.assertTrue(self.is_denied("claude", "Bash",
                                       {"command": 'git commit -m "unclosed'}))

    def test_only_the_bash_tool_is_guarded(self):
        self.assertFalse(self.is_denied("claude", "Read", {"command": "git commit -m x"}))

    def test_words_that_are_not_the_git_token(self):
        for command in ("grep git docs", "echo gitx commit",
                        "cat /usr/share/gitignore x"):
            with self.subTest(command=command):
                self.assertFalse(self.is_denied("claude", "Bash", {"command": command}))

    def test_mixed_command_one_output_for_both_guards(self):
        # Integration: a Claude command that is BOTH a foreground polling wait
        # and a Git write must yield exactly one hook JSON object; the first
        # denial short-circuits the remaining guards.
        command = f"{self.launcher} worker wait abc --timeout 25 && git push"
        code, out = self.bash("claude", "Bash", {"command": command})
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("Run the wait once in the background",
                      hook["permissionDecisionReason"])
        # On Codex the wait guard never denies, so the Git write guard answers.
        code, out = self.bash("codex", "Bash", {"command": command})
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        hook = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hook["permissionDecision"], "deny")
        self.assertIn("AGENT_MANAGER_GIT_OK=1", hook["permissionDecisionReason"])


# -- SessionStart(compact) re-injection capture (Stage 5 fix) ---------------

class ReinjectionCaptureTests(HookTestCase):
    """The Stage 5 fix: after a compaction the re-injected state block is
    followed by the user requests captured AFTER the block was built (not
    yet ingested by the controller), then the block's age line — all inside
    the one JSON object the event may print.

    The fixtures are plain files under the hook's runtime, exactly as the
    controller leaves them: an enrolled marker, a state file with its
    coverage sidecar (current.json), and a prompt spool.
    """

    SESSION = "sess-reinject-1"
    HEADING = ("User requests captured after this block was built "
               "(not yet ingested by the controller)")

    def setUp(self):
        super().setUp()
        marker = self.runtime / "context" / "enrolled" / (
            hashlib.sha256(str(self.repo).encode()).hexdigest()[:16] + ".json")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"session_id": self.SESSION}))
        self.state_dir = self.runtime / "context" / "state" / self.SESSION
        self.state_dir.mkdir(parents=True)
        self.spool_file = self.runtime / "context" / "spool" / (self.SESSION + ".jsonl")

    def build_block(self, spool_offset=0, built_at=None):
        """A state file plus its coverage sidecar, as the controller writes them."""
        (self.state_dir / "current.txt").write_text(
            "trypulacion authoritative harness state (schema 1)\n"
            "STATE BLOCK MARKER\n")
        (self.state_dir / "current.json").write_text(json.dumps({
            "schema_version": 1, "session_id": self.SESSION,
            "snapshot_id": "snap0001",
            "built_at": time.time() if built_at is None else built_at,
            "spool_offset": spool_offset}) + "\n")

    def spool_prompt(self, text, session_id=None):
        """One user_prompt spool line, as the UserPromptSubmit hook writes it."""
        self.spool_file.parent.mkdir(parents=True, exist_ok=True)
        with self.spool_file.open("a") as handle:
            handle.write(json.dumps({
                "record": "user_prompt", "session_id": session_id or self.SESSION,
                "host": "claude", "prompt": text, "prompt_bytes": len(text),
                "ref": "ref", "event_id": uuid.uuid4().hex,
                "timestamp": time.time()}) + "\n")

    def spool_raw(self, line):
        """Append one raw spool line (a corrupt line, or a record the
        listing must not show), creating the spool like the hook would."""
        self.spool_file.parent.mkdir(parents=True, exist_ok=True)
        with self.spool_file.open("a") as handle:
            handle.write(line)

    def compact(self):
        """Run SessionStart(compact); return the one object's additionalContext."""
        code, out, _ = self.run_hook("claude", "SessionStart",
                                     {"cwd": str(self.repo), "source": "compact"})
        self.assertEqual(code, 0)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def section(self, context):
        """The capture section's own text, from the heading to the end."""
        self.assertIn(self.HEADING, context)
        return context.split(self.HEADING, 1)[1]

    def entries(self, context):
        """The listed request lines of the capture section."""
        return [line for line in self.section(context).splitlines()
                if line.startswith("- ")]

    def test_prompt_captured_after_the_block_is_listed_newest_last(self):
        self.build_block()
        self.spool_prompt("first captured request")
        self.spool_prompt("second captured request")
        context = self.compact()
        section = self.section(context)
        self.assertIn("first captured request", section)
        self.assertIn("second captured request", section)
        self.assertLess(section.index("first captured request"),
                        section.index("second captured request"))
        # The block itself and the live status lines stay in the same object.
        self.assertIn("STATE BLOCK MARKER", context)
        self.assertIn(self.call_id, context)
        self.assertRegex(context, r"built \d+ s ago; run `trypulacion interactive "
                                 r"state` before dispatching or accepting")

    def test_prompt_the_block_already_covers_is_not_repeated(self):
        self.spool_prompt("the covered request")
        self.build_block(spool_offset=self.spool_file.stat().st_size)
        self.spool_prompt("the new request")
        context = self.compact()
        section = self.section(context)
        self.assertIn("the new request", section)
        self.assertNotIn("the covered request", context)

    def test_at_most_twenty_entries_with_the_omitted_count(self):
        self.build_block()
        for index in range(25):
            self.spool_prompt("captured request %02d" % index)
        context = self.compact()
        section = self.section(context)
        for index in range(5, 25):  # the newest twenty, newest last
            self.assertIn("captured request %02d" % index, section)
        for index in range(5):  # the oldest five are only counted
            self.assertNotIn("captured request %02d" % index, context)
        self.assertIn("5 more", section)
        self.assertEqual(len(self.entries(context)), 20)

    def test_each_entry_is_bounded_to_500_chars(self):
        self.build_block()
        self.spool_prompt("prefix " + "x" * 800)
        context = self.compact()
        self.assertIn("x" * 490, context)
        self.assertNotIn("x" * 501, context)

    def test_the_listing_is_bounded_to_four_kib(self):
        self.build_block()
        for index in range(12):
            self.spool_prompt("request %02d " % index + "y" * 600)
        context = self.compact()
        section = self.section(context)
        listed = self.entries(context)
        self.assertLess(len(listed), 12)  # the byte bound trimmed older entries
        self.assertLessEqual(len("\n".join(listed).encode("utf-8")), 4096)
        self.assertIn("more", section)
        self.assertIn("request 11", section)  # the newest survived the trim

    def test_a_corrupt_spool_line_is_skipped(self):
        self.build_block()
        self.spool_raw("{ this is not json\n")
        self.spool_prompt("the valid later request")
        context = self.compact()
        section = self.section(context)
        self.assertIn("the valid later request", section)
        self.assertNotIn("not json", section)

    def test_other_records_and_foreign_sessions_are_not_listed(self):
        self.build_block()
        self.spool_raw(json.dumps({"record": "host_compaction",
                                   "session_id": self.SESSION, "host": "claude",
                                   "trigger": "compact", "event_id": "hc0001",
                                   "timestamp": time.time()}) + "\n")
        self.spool_prompt("another session's request", session_id="sess-other")
        self.spool_prompt("this session's request")
        section = self.section(self.compact())
        self.assertIn("this session's request", section)
        self.assertNotIn("another session", section)
        self.assertNotIn("host_compaction", section)

    def test_no_new_prompts_says_none_under_the_heading(self):
        self.build_block()
        self.spool_raw(json.dumps({"record": "host_compaction",
                                   "session_id": self.SESSION, "host": "claude",
                                   "trigger": "compact", "event_id": "hc0002",
                                   "timestamp": time.time()}) + "\n")
        self.assertIn("- (none)", self.section(self.compact()))

    def test_missing_sidecar_fails_open_with_the_age_line(self):
        self.build_block()
        self.spool_prompt("never listed without coverage")
        (self.state_dir / "current.json").unlink()
        context = self.compact()
        self.assertIn("STATE BLOCK MARKER", context)
        self.assertRegex(context, r"built \d+ s ago; run `trypulacion interactive state`")
        self.assertNotIn(self.HEADING, context)
        self.assertNotIn("never listed without coverage", context)

    def test_corrupt_sidecar_fails_open_like_a_missing_one(self):
        self.build_block()
        (self.state_dir / "current.json").write_text("{ not json")
        self.spool_prompt("never listed either")
        context = self.compact()
        self.assertIn("STATE BLOCK MARKER", context)
        self.assertRegex(context, r"built \d+ s ago")
        self.assertNotIn(self.HEADING, context)
        self.assertNotIn("never listed either", context)

    def test_missing_spool_fails_open_with_the_age_line(self):
        self.build_block()  # a sidecar but no spool file at all
        context = self.compact()
        self.assertIn("STATE BLOCK MARKER", context)
        self.assertRegex(context, r"built \d+ s ago")
        self.assertNotIn(self.HEADING, context)

    def test_a_truncated_spool_rescans_from_zero(self):
        self.spool_prompt("the covered request")
        self.build_block(spool_offset=self.spool_file.stat().st_size)
        self.spool_file.unlink()  # replaced by a smaller spool
        self.spool_prompt("the replacement request")
        self.assertIn("the replacement request", self.section(self.compact()))


class OddPathClaimTests(unittest.TestCase):
    """027 Finding 2: a checkout under a path with URI-special characters
    ('?', '#') must still report its headless job claim. The read-only
    sqlite URI is built by quoting the path; raw string interpolation made
    job_claim silently return None (fail open) for such checkouts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        checkout = self.root / "ques?tion#mark" / "checkout"
        bin_dir = checkout / "skills" / "trypulacion" / "bin"
        bin_dir.mkdir(parents=True)
        self.script = bin_dir / "trypulacion-hook"
        shutil.copy2(SOURCE, self.script)
        self.runtime = checkout / "manager" / ".runtime"
        # Item 7b: the checkout under the URI-special path is the profile
        # (manager/config.json present), so the hook reads its runtime.
        (checkout / "manager").mkdir(parents=True, exist_ok=True)
        (checkout / "manager" / "config.json").write_text("{}\n")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / ".trypulacion").mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.ident = "999888777666"
        store = Store(self.runtime)
        store.save({"id": self.ident, "status": "running", "objective": "Fix the claim read",
                    "folder": str(self.repo), "repository": str(self.repo)})
        store.set_claim(self.repo, self.ident)
        store.db.close()

    def test_claim_reported_from_a_uri_special_path(self):
        proc = subprocess.run(
            [SYSTEM_PYTHON, "-I", str(self.script), "--host", "claude", "SessionStart"],
            input=json.dumps({"cwd": str(self.repo)}), text=True, capture_output=True,
            timeout=60, cwd=str(self.root), env=hook_env(self.home))
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        out = proc.stdout.strip()
        self.assertTrue(out, "the hook stayed silent: the claim was not read")
        context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(self.ident, context)
        self.assertIn("Fix the claim read", context)


if __name__ == "__main__":
    unittest.main()
