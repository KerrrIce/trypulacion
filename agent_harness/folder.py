"""A job folder edited in place.

The manager works in the person's own checkout, so the controller never moves
their HEAD, branch or index. Its checkpoints are snapshot commits built through a
private index and kept under refs/agent-manager/, and every diff compares two
snapshots, so commits the manager makes in between cannot hide work.
"""
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

REF_PREFIX = "refs/agent-manager"
# Where a manager drafts stage files inside the folder. Agent hosts such as Claude
# Code refuse inline JSON in shell commands, so stages travel as files; this
# directory is kept out of git, and so out of every snapshot and diff. The
# former `.agent-manager/` name (Publish 3) is excluded and protected the same
# way while it is present, and the project files are read from it while the
# new ones do not exist (project_path).
DRAFTS = ".trypulacion/"
LEGACY_DRAFTS = ".agent-manager/"
#: The project's working documents (item 2): plans, specs, debug notes,
#: reports, reviews and handoffs live in <project>/.docs/<type>/, versioned by
#: their own private Git repository inside .docs (agent_harness.docs) and kept
#: out of the code repository the same way the stage drafts are. No trailing
#: slash, so a `.docs` symlink in a worktree is excluded too.
DOCS = ".docs"
#: The project's default worker checks (Task 8), at the repository top level:
#: implement and verify calls merge them ahead of the stage's own checks
#: (worker.read_project_checks), and Folder.protected() denies every sandboxed
#: write to the file whether or not it exists yet.
CHECKS_FILE = ".trypulacion/checks.json"
LEGACY_CHECKS_FILE = ".agent-manager/checks.json"
#: The project-level configuration (item 8b): the roles a project sets. The
#: controller reads it when a call starts; Folder.protected() denies every
#: sandboxed write to it, exactly like the checks file. Defined here — this
#: module stays importable alone (the pinned graph bundle ships it without
#: the rest of the package) — and re-exported by config.py.
PROJECT_CONFIG_FILE = ".trypulacion/config.json"
LEGACY_PROJECT_CONFIG_FILE = ".agent-manager/config.json"
PROJECT_CONFIG = PROJECT_CONFIG_FILE
#: Every project file under both names: what Folder.protected() denies.
PROJECT_FILES = (CHECKS_FILE, PROJECT_CONFIG_FILE, LEGACY_CHECKS_FILE, LEGACY_PROJECT_CONFIG_FILE)
EXCLUDE_HEADER = "# trypulacion stage drafts"
LEGACY_EXCLUDE_HEADERS = ("# agent-manager stage drafts",)


def project_path(root, name, legacy_name):
    """A project file under the new name, or the former one while only it exists.

    Nothing is moved: a repository that still carries `.agent-manager/` keeps
    working, and one that gains `.trypulacion/` is read from there.
    """
    new, legacy = Path(root) / name, Path(root) / legacy_name
    if not new.exists() and legacy.exists():
        return legacy
    return new


def project_checks_path(root):
    """`<root>/.trypulacion/checks.json`, or the former `.agent-manager/checks.json`
    while only it exists."""
    return project_path(root, CHECKS_FILE, LEGACY_CHECKS_FILE)


def project_config_path(root):
    """`<root>/.trypulacion/config.json`, or the former `.agent-manager/config.json`
    while only it exists (config.py re-exports this)."""
    return project_path(root, PROJECT_CONFIG_FILE, LEGACY_PROJECT_CONFIG_FILE)
IDENTITY = {"GIT_AUTHOR_NAME": "agent-manager", "GIT_AUTHOR_EMAIL": "agent-manager@localhost",
            "GIT_COMMITTER_NAME": "agent-manager", "GIT_COMMITTER_EMAIL": "agent-manager@localhost"}


class FolderBusy(RuntimeError):
    def __init__(self, holder):
        super().__init__(f"Another worker call holds this repository: {holder}")
        self.holder = holder


LISTED_PATHS = 200  # paths named in an ignore-change report; the rest are counted


def run_git(cwd, *args, env=None, strip=True, input=None):
    result = subprocess.run(["git", "-C", str(cwd), *args], text=True,
                            capture_output=True, env=env, input=input)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"git {args[0]} failed")
    return result.stdout.strip() if strip else result.stdout


def git_paths(cwd, *args, env=None):
    """Paths from a git command run with -z, exactly as named."""
    return [path for path in run_git(cwd, *args, env=env, strip=False).split("\0") if path]


def listed(paths):
    return {"paths": paths[:LISTED_PATHS], "count": len(paths)}


class Folder:
    def __init__(self, path):
        path = Path(path).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"Folder does not exist: {path}")
        try:
            top = run_git(path, "rev-parse", "--show-toplevel")
        except RuntimeError as exc:
            raise ValueError(f"Folder must be inside a Git repository: {path}") from exc
        self.path, self.root = path, Path(top).resolve()

        def git_path(*args):
            return Path(run_git(path, "rev-parse", "--path-format=absolute", *args)).resolve()

        self.git_dir = git_path("--git-dir")
        self.common_dir = git_path("--git-common-dir")
        # Honours core.hooksPath, so a relocated hooks directory is protected too.
        self.hooks = git_path("--git-path", "hooks")
        self.index = git_path("--git-path", "index")
        self.exclude = git_path("--git-path", "info/exclude")

    @property
    def relative(self):
        return self.path.relative_to(self.root).as_posix() or "."

    def protected(self):
        """Paths no sandboxed process may write, even inside the folder."""
        files = [self.common_dir / "config", self.git_dir / "config.worktree",
                 *(self.root / name for name in PROJECT_FILES)]
        # AM-001 prevention: `git stash push -u` updates refs/stash and its
        # reflog before it resets or cleans the working tree, so denying these
        # four writes makes an accidental stash fail ('Cannot save the current
        # status') before any working-file byte changes. Verified empirically
        # on git 2.55.0 for a fresh stash, an existing loose or packed one and
        # a linked worktree (docs/SANDBOX_NOTES.md). --git-path resolves
        # per-worktree vs shared paths, so a linked worktree's stash ref in
        # the common directory is covered. packed-refs stays writable: a new
        # stash only locks the loose refs/stash, shadowing any packed entry.
        for ref in ("refs/stash", "logs/refs/stash"):
            base = Path(run_git(self.path, "rev-parse", "--path-format=absolute", "--git-path", ref)).resolve()
            files += [base, Path(f"{base}.lock")]
        return [self.hooks], files

    def inside(self, cwd=None, extra_roots=(), require_exists=True):
        """Resolve a working directory that must lie in the folder or a granted path."""
        target = (self.path / cwd).resolve() if cwd else self.path
        roots = [self.path, *(Path(root) for root in extra_roots)]
        if not any(target == root or root in target.parents for root in roots):
            raise ValueError(f"Working directory {target} is outside the folder {self.path} and its writable paths")
        if require_exists and not target.is_dir():
            raise ValueError(f"Working directory does not exist: {target}")
        return target

    def exclude_drafts(self):
        """Keep the manager's stage drafts and the project's .docs working
        documents out of git. Local to this clone: only .git/info/exclude
        changes, never a tracked .gitignore. The former `.agent-manager/`
        drafts folder is excluded too when the repository still has one."""
        self.exclude.parent.mkdir(parents=True, exist_ok=True)
        with (self.common_dir / "info" / "trypulacion-exclude.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = self.exclude.read_text() if self.exclude.exists() else ""
            lines = current.splitlines()
            # The former drafts folder only while present: a fresh repository
            # never learns the old name.
            names = [DRAFTS, *([LEGACY_DRAFTS] if (self.root / LEGACY_DRAFTS).exists() else []), DOCS]
            missing = [name for name in names if name not in lines]
            if not missing:
                return
            separator = "" if not current or current.endswith("\n") else "\n"
            headers = (EXCLUDE_HEADER, *LEGACY_EXCLUDE_HEADERS)
            header = "" if any(known in lines for known in headers) else EXCLUDE_HEADER + "\n"
            self.exclude.write_text(f"{current}{separator}{header}" + "\n".join(missing) + "\n")

    def snapshot(self, ref, message, scratch, since=None, create_only=False):
        """Commit the whole working tree (tracked and untracked, minus ignored files)
        to `ref`, or to no ref at all for a throwaway look, without touching the
        user's index, HEAD or branch.

        `since` is the previous snapshot in the same chain. Its files that are still
        on disk stay in this one even when an ignore rule now hides them, so a new
        rule never reads as a deletion; ignore_changes() names them.

        `create_only` asks for a ref that must not exist: the update-ref runs
        through `--stdin` with a `create` line (hash-agnostic — a hardcoded
        all-zero old value would assume SHA-1's 40 digits and fail in a SHA-256
        repository), so no caller can move an earlier snapshot's ref (item 3's
        pre-cleanup refs; a loser of the race retries with the next name).
        """
        scratch.mkdir(parents=True, exist_ok=True)
        index = scratch / f"snapshot-index-{uuid.uuid4().hex}"
        if self.index.exists():
            # Starting from a copy reuses Git's stat cache instead of rehashing every file.
            shutil.copyfile(self.index, index)
        env = {**os.environ, **IDENTITY, "GIT_INDEX_FILE": str(index)}
        listing = index.with_name(index.name + "-kept")
        try:
            run_git(self.root, "add", "--all", "--", ".", env=env)
            if since:
                present = set(git_paths(self.root, "ls-files", "-z", env=env))
                kept = [path for path in git_paths(self.root, "ls-tree", "-r", "-z", "--name-only", since)
                        if path not in present and self.on_disk(path)]
                if kept:
                    listing.write_text("\0".join(kept))
                    run_git(self.root, "add", "--force", f"--pathspec-from-file={listing}", "--pathspec-file-nul",
                            env={**env, "GIT_LITERAL_PATHSPECS": "1"})
            tree = run_git(self.root, "write-tree", env=env)
            parent = subprocess.run(["git", "-C", str(self.root), "rev-parse", "--verify", "--quiet", "HEAD"],
                                    text=True, capture_output=True).stdout.strip()
            commit = run_git(self.root, "commit-tree", tree, *(["-p", parent] if parent else []),
                             "-m", message, env=env)
            if ref:
                if create_only:
                    run_git(self.root, "update-ref", "--stdin",
                            input=f"create {ref} {commit}\n")
                else:
                    run_git(self.root, "update-ref", ref, commit)
        finally:
            index.unlink(missing_ok=True)
            listing.unlink(missing_ok=True)
        return commit

    def on_disk(self, path):
        """A file or symlink, as a snapshot holds them; a directory in its place is
        new content, not the same file."""
        full = self.root / path
        return full.is_symlink() or full.is_file()

    def ignore_changes(self, base, after):
        """Files an ignore rule affects in a chain of snapshots, so a review can
        tell them from real deletions and additions.

        ignored_kept: ignored now, still on disk, and kept in the snapshots (see
        `since`) because an earlier one held them, so they do not show as deleted.
        They stay listed for as long as the chain keeps them.
        newly_visible: shown as added, but older than the base snapshot, so they
        existed before it and an ignore rule hid them then.
        """
        scope = ["--", self.relative]
        held = git_paths(self.root, "ls-tree", "-r", "-z", "--name-only", after, *scope)
        # Tracked files are never reported as ignored, so these are exactly the files
        # that only `since` kept in the snapshot.
        ignored = sorted(self.check_ignored(held))
        started = int(run_git(self.root, "show", "-s", "--format=%ct", base))
        added = git_paths(self.root, "diff", "--name-only", "--diff-filter=A", "-z", base, after, *scope)
        visible = sorted(path for path in added
                         if self.on_disk(path) and (self.root / path).lstat().st_mtime < started)
        return {"ignored_kept": listed(ignored), "newly_visible": listed(visible)}

    def check_ignored(self, paths, *, no_index=False):
        if not paths:
            return []
        result = subprocess.run(["git", "-C", str(self.root), "check-ignore", *(["--no-index"] if no_index else []), "--stdin", "-z"],
                                input="\0".join(paths), text=True, capture_output=True)
        if result.returncode not in (0, 1):
            raise RuntimeError(result.stderr.strip() or "git check-ignore failed")
        return [path for path in result.stdout.split("\0") if path]

    def tree(self, commit):
        return run_git(self.root, "rev-parse", f"{commit}^{{tree}}")

    def set_ref(self, ref, commit):
        run_git(self.root, "update-ref", ref, commit)

    def export_snapshot(self, commit, destination):
        """Materialize review sources under the protected controller runtime, not a worktree."""
        import io
        import tarfile

        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(["git", "-C", str(self.root), "archive", commit], check=True, capture_output=True)
        with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
            archive.extractall(destination, filter="data")

    def files(self):
        return run_git(self.path, "ls-files")

    def diff(self, base, head, stat=False):
        # Full diffs find copies so a module moved behind a shim is not counted twice.
        return run_git(self.root, "diff", *(["--stat"] if stat else ["--find-copies"]), base, head,
                       "--", self.relative)

    def lock(self, locks_dir, holder):
        """Hold the repository for one worker call. The returned descriptor is
        passed to the detached runner, which keeps the lock until it exits.

        Snapshots cover the whole repository, so the lock does too: two folders in
        one repository would otherwise see each other's edits in their diffs.
        """
        locks_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(str(self.root).encode()).hexdigest()[:16]
        fd = os.open(locks_dir / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            current = os.read(fd, 4096).decode(errors="replace")
            os.close(fd)
            try:
                current = json.loads(current)
            except ValueError:
                pass
            raise FolderBusy(current) from None
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"holder": holder, "repository": str(self.root),
                                 "since": time.time()}).encode())
        return fd


def repository_identity(folder):
    """Stable id of the Git repository, independent of worktree."""
    return "r-" + hashlib.sha256(str(folder.common_dir).encode("utf-8")).hexdigest()[:16]
