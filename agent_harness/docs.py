"""The project's working documents: ``.docs/<type>/`` with its own Git repository.

Plans, specs, debug notes, reports, reviews and handoffs describe jobs without
being part of the project's code repository: they live in ``.docs/<type>/`` at
the repository root, are kept out of the code repository's snapshots and diffs
(:meth:`agent_harness.folder.Folder.exclude_drafts`) and are versioned by a
private Git repository inside ``.docs`` itself. The controller commits that
repository once when a job finishes, with the job id in the message
(:meth:`agent_harness.engine.Engine.docs_commit`), and never pushes it; the
code repository's index, HEAD and refs are never touched by any of this.
"""
import os
import subprocess
from pathlib import Path

from .folder import DOCS, IDENTITY, Folder, run_git

#: The six working-document types, as the subfolder names under ``.docs``.
DOCS_TYPES = ("plans", "specs", "debug", "reports", "reviews", "handoff")


def _project_root(folder):
    """(project root, its Folder or None) for a target folder.

    The root is the repository root a :class:`Folder` resolves, so a
    subfolder of the project addresses the same ``.docs``. A folder that is
    not inside a Git repository is its own project root and gets no Folder:
    the exclude step is then skipped silently, because there is no
    ``.git/info/exclude`` to write.
    """
    path = Path(folder).expanduser()
    if not path.is_dir():
        raise ValueError(f"Folder does not exist: {path}")
    try:
        project = Folder(path)
        return project.root, project
    except ValueError:
        return path.resolve(), None


def _exclude_docs(folder):
    """Keep the freshly created ``.docs`` out of the code repository's git
    (Folder.exclude_drafts, idempotent, ``.git/info/exclude`` only), so a
    user's own ``git add -A`` right after ``docs init`` never stages ``.docs``
    as an embedded repository. A project folder that is not a Git repository
    (folder None) has no exclude file: skipped silently."""
    if folder is not None:
        folder.exclude_drafts()


def _docs_directory(root):
    """The project root's existing ``.docs`` directory, or None when absent.

    A symlink to a directory is followed; anything else that exists under the
    name is refused before a single byte is changed.
    """
    docs = root / DOCS
    if not (docs.exists() or docs.is_symlink()):
        return None
    if not docs.is_dir():
        raise ValueError(f"{docs} exists and is not a directory (or a symlink to one); "
                         "refusing to touch it")
    return docs


def docs_git(docs, root, *args, env=None):
    """Run git in the ``.docs`` repository, and nowhere else.

    Repository discovery stops at the project root (GIT_CEILING_DIRECTORIES):
    a broken ``.docs/.git`` must fail as ``not a git repository``, never
    silently discover and then write to the enclosing code repository.
    """
    ceiling = {**(env or os.environ), "GIT_CEILING_DIRECTORIES": str(root)}
    return run_git(docs, *args, env=ceiling)


def _ensure_repository(docs, root):
    """Initialise ``.docs``' own private Git repository when it has none."""
    if (docs / ".git").exists():
        return False
    docs_git(docs, root, "init", "-q")
    return True


def init_docs(folder):
    """Create ``.docs`` with the six type subfolders and its own repository.

    Idempotent: an existing ``.docs`` keeps its files, gains only the missing
    subfolders, and an existing ``.docs/.git`` is left alone. The project's
    exclude file gains ``.docs`` (idempotently), so the new repository is
    never staged as an embedded one. Returns the path, the subfolders created
    and whether a repository was initialised.
    """
    root, project = _project_root(folder)
    docs = _docs_directory(root)
    if docs is None:
        docs = root / DOCS
        docs.mkdir()
    created = [name for name in DOCS_TYPES if not (docs / name).exists()]
    for name in created:
        (docs / name).mkdir()
    initialised = _ensure_repository(docs, root)
    _exclude_docs(project)
    return {"path": str(docs), "created": created, "repository_initialised": initialised}


# Command-line-only configuration for every commit in the .docs repository
# (never written to any config file): git 2.55 runs `git maintenance
# run --auto --quiet --detach` after a commit when its loose-object estimate
# trips, and that detached process can outlive and race a later cleanup of
# the project — the Errno 66 teardown race documented in
# tests/test_worker.py FolderFixtureGitMaintenanceTests. A .docs repository
# is tiny and never needs auto maintenance.
QUIET_MAINTENANCE = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")


def _commit(docs, root, message):
    """Commit with the user's Git identity, falling back to the controller's
    own when none can be resolved: the fallback travels in environment
    variables for this one command only, and Git configuration is never
    written. `git var` reports exactly what git would refuse to auto-detect,
    so both identities are probed before the commit runs. The commit itself
    runs with auto maintenance disabled on the command line (see
    QUIET_MAINTENANCE), which real .docs repositories benefit from too."""
    env = None
    for name in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        probe = subprocess.run(["git", "-C", str(docs), "var", name],
                               capture_output=True, text=True,
                               env={**os.environ, "GIT_CEILING_DIRECTORIES": str(root)})
        if probe.returncode:
            env = {**os.environ, **IDENTITY}
            break
    docs_git(docs, root, *QUIET_MAINTENANCE, "commit", "-m", message, env=env)


def _message(job_id, message):
    text = (message or "").strip()
    if job_id and job_id not in text:
        text = f"{text} (job {job_id})" if text else f"trypulacion job {job_id}: working documents"
    return text or "trypulacion working documents"


def commit_docs(folder, job_id=None, message=None):
    """Commit everything in the project's ``.docs`` repository.

    A quiet success (``committed: False``) when the project has no ``.docs``
    (nothing is created) or when the repository holds nothing to commit; the
    repository is initialised first when ``.docs`` exists without a ``.git``
    (and the project's exclude file then gains ``.docs``, exactly as
    ``docs init`` writes it). The message names the job id when one is given.
    Never pushes, and never touches the code repository's index, HEAD or refs.
    """
    root, project = _project_root(folder)
    docs = _docs_directory(root)
    if docs is None:
        return {"path": str(root / DOCS), "committed": False, "reason": "no .docs"}
    initialised = _ensure_repository(docs, root)
    if initialised:
        _exclude_docs(project)
    # The repository the commands below run in is exactly .docs: a .git that
    # does not resolve there is an error, never a write to another repository.
    resolved = Path(docs_git(docs, root, "rev-parse", "--show-toplevel")).resolve()
    if resolved != Path(docs).resolve():
        raise RuntimeError(f"{docs} does not hold its own Git repository "
                           f"(resolves to {resolved}); refusing to commit elsewhere")
    docs_git(docs, root, "add", "-A")
    if not docs_git(docs, root, "status", "--porcelain"):
        return {"path": str(docs), "committed": False, "reason": "nothing to commit",
                "initialised": initialised}
    text = _message(job_id, message)
    _commit(docs, root, text)
    return {"path": str(docs), "committed": True,
            "commit": docs_git(docs, root, "rev-parse", "HEAD"), "message": text,
            "initialised": initialised}
