"""A6: the git accident guard (AM-001 prevention).

Two independent layers, neither a security boundary:

- a small `git` wrapper installed first on each worker call's PATH refuses the
  commands that can hide or discard the user's uncommitted work (stash, reset
  --hard/--merge/--keep, clean, restore, switch, rebase and checkout path
  restoration) and execs the real git for everything else with the original
  argv unchanged, after git's global options (-C, -c, --git-dir, ...) are
  skipped with their separate values consumed;
- `Folder.protected()` denies writes to the stash ref and its reflog (and
  their .lock files), so a real `git stash push -u` fails before any
  working-file byte changes (verified on git 2.55.0; see
  docs/SANDBOX_NOTES.md). A sandboxed child could still bypass the wrapper
  with an absolute path such as /usr/bin/git, but not the Seatbelt denial.

The real-Seatbelt test needs the outer host (Seatbelt does not nest inside a
controller sandbox) and skips in-worker with OUTER-HOST-ONLY: through the
shared tests/host_only.py helper; the manager runs it outside.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# The sibling helper module is a plain top-level module, importable however
# this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness.folder import Folder
from agent_harness.sandbox import SANDBOX_EXEC, seatbelt_profile
from agent_harness.worker import install_git_guard

SEATBELT = Path(SANDBOX_EXEC).exists()

# A stand-in for the real git that records its exact argv, NUL-separated.
RECORDER = "#!/bin/sh\nfor a in \"$@\"; do printf '%s\\0' \"$a\" >> \"$GUARD_RECORD\"; done\necho recorder-ran\n"

ALLOWED = [
    [],
    ["status"],
    ["diff"],
    ["log", "-p", "HEAD"],
    ["--version"],
    ["commit", "-m", "a message with spaces and 'quotes'"],
    ["checkout", "-b", "new"],
    ["checkout", "-Bnew2"],
    ["checkout", "--branch", "new3"],
    ["-C", "@DIR@", "log"],
    ["-C", "@DIR@", "-c", "a.b=c", "status", "--porcelain"],
    ["-c", "a.b=c", "-C", "@DIR@", "status"],
    ["reset"],
    ["reset", "--soft", "HEAD~1"],
    ["-c", "x.y=--hard", "reset"],
    ["--git-dir=@GITDIR@", "status"],
    ["--git-dir", "@GITDIR@", "log", "-1"],
]

BLOCKED = [
    ["stash"],
    ["stash", "push", "-u"],
    ["stash", "pop"],
    ["-C", "@DIR@", "stash", "list"],
    ["-c", "k=v", "reset", "--hard"],
    ["reset", "--hard"],
    ["reset", "--hard", "HEAD~1"],
    ["reset", "--merge"],
    ["reset", "--keep"],
    ["-C", "@DIR@", "reset", "--hard"],
    ["clean"],
    ["clean", "-fdx"],
    ["restore", "file.txt"],
    ["restore", "--staged", "file.txt"],
    ["switch", "main"],
    ["switch", "-c", "fresh"],
    ["rebase"],
    ["rebase", "--autostash", "main"],
    ["checkout", "--", "file.txt"],
    ["checkout", "."],
    ["checkout", "main"],
    ["checkout", "HEAD~1", "file.txt"],
    ["checkout", "--", "-b"],
    ["--git-dir=@GITDIR@", "reset", "--hard"],
    ["--git-dir", "@GITDIR@", "reset", "--hard"],
    ["-C", "@DIR@", "-c", "a=b", "checkout", "--", "."],
]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class GuardFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Test project\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")
        self.recorder = self.root / "recorder-git"
        self.recorder.write_text(RECORDER)
        self.recorder.chmod(0o755)
        self.record = self.root / "record.txt"
        self.bin = install_git_guard(self.root / "scratch", real_git=str(self.recorder))
        self.guard = self.bin / "git"

    def tearDown(self):
        self.tmp.cleanup()

    def run_guard(self, args, **kwargs):
        env = {**os.environ, "GUARD_RECORD": str(self.record)}
        return subprocess.run([str(self.guard), *[self.expand(a) for a in args]],
                              capture_output=True, text=True, env=env, **kwargs)

    def expand(self, arg):
        return (arg.replace("@DIR@", str(self.repo)).replace("@GITDIR@", str(self.repo / ".git")))


class GuardArgumentTests(GuardFixture):
    def test_real_git_path_with_shell_characters_is_literal(self):
        unusual = self.root / "git with 'quotes' $(false)"
        unusual.write_text(RECORDER)
        unusual.chmod(0o755)
        guard = install_git_guard(self.root / "quoted", real_git=str(unusual)) / "git"
        run = subprocess.run([str(guard), "status"], capture_output=True, text=True,
                             env={**os.environ, "GUARD_RECORD": str(self.record)})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.record.read_bytes(), b"status\0")

    def test_allowed_commands_reach_the_real_git_with_identical_argv(self):
        for args in ALLOWED:
            with self.subTest(args=args):
                self.record.unlink(missing_ok=True)
                run = self.run_guard(args)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.strip(), "recorder-ran")
                recorded = self.record.read_bytes().split(b"\0")[:-1] if self.record.exists() else []
                self.assertEqual(recorded, [self.expand(a).encode() for a in args])

    def test_blocked_commands_are_refused_with_an_instruction_to_report(self):
        for args in BLOCKED:
            with self.subTest(args=args):
                self.record.unlink(missing_ok=True)
                run = self.run_guard(args)
                self.assertNotEqual(run.returncode, 0, args)
                self.assertIn("manager", run.stderr)
                self.assertFalse(self.record.exists() and self.record.read_bytes(),
                                 "the real git must not run for a blocked command")

    def test_the_guard_passes_real_git_through_unchanged(self):
        # Against the real git: same output as calling git directly.
        (self.repo / "README.md").write_text("dirty\n")
        (self.repo / "untracked.txt").write_text("u\n")
        real = install_git_guard(self.root / "real-bin") / "git"
        for args in (["status", "--porcelain"], ["-C", str(self.repo), "log", "--oneline"],
                     ["diff"]):
            with self.subTest(args=args):
                guarded = subprocess.run([str(real), *args], cwd=self.repo,
                                         capture_output=True, text=True)
                direct = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
                self.assertEqual(guarded.returncode, direct.returncode, guarded.stderr)
                self.assertEqual(guarded.stdout, direct.stdout)
        # A new branch passes through and is really created.
        self.assertEqual(subprocess.run([str(real), "checkout", "-b", "side"], cwd=self.repo,
                                       capture_output=True, text=True).returncode, 0)
        self.assertEqual(git(self.repo, "branch", "--show-current"), "side")


class GuardedStashTests(GuardFixture):
    """The wrapper alone preserves a dirty fixture when a stash is attempted."""

    def dirty(self):
        (self.repo / "README.md").write_text("precious modification\n")
        (self.repo / "untracked.txt").write_text("precious untracked\n")
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "nested.txt").write_text("precious nested untracked\n")
        return {str(path.relative_to(self.repo)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.repo.rglob("*"))
                if path.is_file() and ".git/" not in str(path.relative_to(self.repo))}

    def test_blocked_stash_leaves_every_working_file_byte_identical(self):
        before = self.dirty()
        guarded = install_git_guard(self.root / "scratch2")  # the real git
        run = subprocess.run([str(guarded / "git"), "stash", "push", "-u", "-m", "probe"],
                             cwd=self.repo, capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("manager", run.stderr)
        after = {str(path.relative_to(self.repo)): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(self.repo.rglob("*"))
                 if path.is_file() and ".git/" not in str(path.relative_to(self.repo))}
        self.assertEqual(after, before)
        self.assertEqual(git(self.repo, "stash", "list"), "")

    def test_the_unguarded_stash_would_destroy_the_same_fixture(self):
        """Control: without the guard the fixture state really is stashable."""
        self.dirty()
        run = subprocess.run(["git", "stash", "push", "-u", "-m", "probe"], cwd=self.repo,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.repo / "README.md").read_text(), "Test project\n")
        self.assertFalse((self.repo / "untracked.txt").exists())


class StashRefProtectionTests(GuardFixture):
    def stash_paths(self, repo):
        _, files = Folder(repo).protected()
        return files

    def test_folder_protects_the_stash_ref_reflog_and_their_lock_files(self):
        for name in ("refs/stash", "refs/stash.lock", "logs/refs/stash", "logs/refs/stash.lock"):
            self.assertIn(self.repo / ".git" / name, self.stash_paths(self.repo))

    def test_linked_worktree_stash_paths_use_the_common_directory(self):
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", str(linked), "-b", "side")
        files = self.stash_paths(linked)
        for name in ("refs/stash", "refs/stash.lock", "logs/refs/stash", "logs/refs/stash.lock"):
            self.assertIn(self.repo / ".git" / name, files)

    def test_profiles_deny_writes_to_the_stash_paths(self):
        files = self.stash_paths(self.repo)
        profile = seatbelt_profile([self.repo], protected_files=files)
        self.assertGreater(profile.index(f'(literal "{self.repo / ".git" / "refs" / "stash.lock"}")'),
                           profile.index(f'(subpath "{self.repo}")'))
        for path in files:
            self.assertIn(f'(literal "{path}")', profile)


@unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
class StashRefSeatbeltTests(GuardFixture):
    """Real Seatbelt on a disposable dirty fixture; needs the outer host, so
    it skips in-worker with OUTER-HOST-ONLY: and the manager runs it."""

    def setUp(self):
        super().setUp()
        host_only.skip_unless_outer_host(
            self, why="a real Seatbelt profile over the dirty fixture is needed")

    def tree_state(self):
        return {str(path.relative_to(self.repo)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.repo.rglob("*"))
                if path.is_file() and ".git/" not in str(path.relative_to(self.repo))}

    def test_denied_stash_refs_make_a_real_stash_fail_before_touching_the_worktree(self):
        (self.repo / "README.md").write_text("precious modification\n")
        (self.repo / "untracked.txt").write_text("precious untracked\n")
        before = self.tree_state()
        folder = Folder(self.repo)
        profile = seatbelt_profile([self.repo], *folder.protected())
        run = subprocess.run([SANDBOX_EXEC, "-p", profile, "git", "stash", "push", "-u", "-m", "probe"],
                             cwd=self.repo, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertEqual(self.tree_state(), before)
        self.assertEqual(git(self.repo, "stash", "list"), "")
        self.assertFalse((self.repo / ".git" / "refs" / "stash").exists())
        # Ordinary git keeps working under the same profile.
        status = subprocess.run([SANDBOX_EXEC, "-p", profile, "git", "status", "--porcelain"],
                                cwd=self.repo, capture_output=True, text=True, timeout=120)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("M README.md", status.stdout)

    def test_without_the_denial_the_same_stash_succeeds_and_cleans_the_fixture(self):
        (self.repo / "README.md").write_text("precious modification\n")
        (self.repo / "untracked.txt").write_text("precious untracked\n")
        profile = seatbelt_profile([self.repo])
        run = subprocess.run([SANDBOX_EXEC, "-p", profile, "git", "stash", "push", "-u", "-m", "probe"],
                             cwd=self.repo, capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.repo / "README.md").read_text(), "Test project\n")
        self.assertFalse((self.repo / "untracked.txt").exists())


if __name__ == "__main__":
    unittest.main()
