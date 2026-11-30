"""Sandbox launch helpers for Graphify builds."""
import json
import os
import sqlite3
from pathlib import Path
from ... import sandbox
from ...sandbox import BoundaryError
from . import graph
from .graph import BINDINGS_DIR_NAME, read_stage_bindings, scope_directory_name

#: Bound on the native-extension files measured for one Graphify launch
#: (Task 7a): the base interpreter's lib-dynload plus the venv's native
#: extensions stay far below this on this host; the cap keeps a pathological
#: tree deterministic (sorted, truncated) instead of slow.
EXTENSION_FILE_LIMIT = 400

#: Per-process cache of graphify_runtime_roots results: the measurement is
#: pure (realpaths plus otool) and the layout does not change under a
#: controller, while every build's wrapper would otherwise re-run it.
_RUNTIME_ROOTS_CACHE: dict[str, dict] = {}


def _extension_load_files(base: Path, venv_root) -> list[str]:
    """Every native-extension file this launch may dlopen, deterministically:
    the base interpreter's ``lib*/python*/lib-dynload/*.so`` (always — a
    plain interpreter's ``_ssl`` links openssl just the same) and, for a venv
    launch, every ``*.so``/``*.dylib`` under the realpath'd venv root
    (tree-sitter bindings and friends). Realpaths, deduplicated and sorted.
    Symlinks resolve to their real file so a linked-in extension is measured
    once. Over :data:`EXTENSION_FILE_LIMIT` files the measurement FAILS
    CLOSED with :class:`~agent_harness.sandbox.BoundaryError` naming the cap
    (7a-review carry-over): a truncated list would admit only some of the
    extensions Python dlopens, and the sandboxed build would die at import
    under a profile that looked complete — held ``needs_setup`` beats that."""
    files: set[str] = set()

    def admit(path: Path) -> None:
        try:
            real = Path(os.path.realpath(str(path)))
        except OSError:
            return
        if real.is_file() and not real.is_symlink() and real.suffix in (".so", ".dylib"):
            files.add(str(real))

    prefix = base.parent.parent  # framework Versions/<v> or a plain prefix
    for dynload in sorted(prefix.glob("lib*/python*/lib-dynload")):
        for path in sorted(dynload.glob("*.so")):
            admit(path)
    if venv_root is not None:
        venv_root = Path(venv_root)
        for pattern in ("*.so", "*.dylib"):
            for path in sorted(venv_root.rglob(pattern)):
                admit(path)
    measured = sorted(files)
    if len(measured) > EXTENSION_FILE_LIMIT:
        raise BoundaryError(
            f"the launch measures {len(measured)} native-extension files, over the "
            f"{EXTENSION_FILE_LIMIT}-file cap; refusing to truncate the measurement — "
            "narrow the venv or raise the cap")
    return measured


def graphify_runtime_roots(interpreter):
    """The Graphify launch interpreter's measured read roots and load literals.

    The real Graphify on this host is a uv tool venv: the interpreter named
    in the entry point (``~/.local/share/uv/tools/graphifyy/bin/python``) is
    a symlink onto a Homebrew python, and the distribution itself lives in
    the venv (``pyvenv.cfg`` plus ``lib/*/site-packages``). exec'ing only the
    base interpreter's roots — the first outer-host attempt — fails at
    execvp and would fail again at import. The launch therefore needs, all
    measured from the real interpreter:

    * the realpath'd VENV ROOT: the nearest ancestor directory holding
      ``pyvenv.cfg`` (a venv puts the interpreter at ``<venv>/bin/python``,
      so the walk is bounded at two levels); it covers ``pyvenv.cfg`` and
      the site-packages tree. Never a whole ``~/.local/share/uv`` and never
      the home directory — the venv root is the widest slice.
    * ``sandbox.executable_runtime_roots`` of the realpath'd base interpreter
      the symlink execs into (the keg with its framework and stdlib).
    * the NON-MEASURED-BY-THE-INTERPRETER half: native extensions Python
      dlopens at RUNTIME — the base interpreter's ``lib-dynload/*.so``
      (``_ssl``/``_hashlib`` link Homebrew ``openssl@3`` the interpreter
      binary itself does not) and every ``*.so``/``*.dylib`` under the venv
      root (tree-sitter bindings) — each measured with the same
      ``executable_runtime_roots``/``executable_library_paths`` pair and
      merged, so their kegs and load spellings join the profile while the
      root rules stay (never a whole ``/opt/homebrew``, never the home).
    * every spelling on the exec chain — the symlink as spelled, each
      ``readlink`` hop along the way (``/opt/homebrew/opt/python@3.14/…``)
      and the final realpath — as load literals, so ``maintenance_profile``
      allows each spelling and adds every symlinked ancestor hop exactly as
      3a/3b-2 do for dylib load paths; each spelling resolves inside a
      declared root or the profile refuses it.

    Returns ``{"roots": [...], "library_paths": [...]}`` (sorted,
    deduplicated; file reads plus the otool measurement only, cached per
    interpreter for the controller process)."""
    key = str(interpreter)
    cached = _RUNTIME_ROOTS_CACHE.get(key)
    if cached is not None:
        return cached
    spelling = Path(str(interpreter)).expanduser()
    real = Path(os.path.realpath(str(spelling)))
    roots = {str(root) for root in sandbox.executable_runtime_roots(str(spelling))}
    libraries = set(sandbox.executable_library_paths(str(spelling)))
    venv_root = None
    for parent in (spelling.parent, spelling.parent.parent):
        if (parent / "pyvenv.cfg").is_file():
            venv_root = Path(os.path.realpath(str(parent)))
            roots.add(str(venv_root))
            # Every spelling on the exec chain resolves onto the base
            # interpreter (inside its roots), so the profile accepts them as
            # load literals and covers each hop's symlinked ancestors.
            hop = spelling
            for _ in range(8):  # a bounded walk; chains are shallow
                libraries.add(str(hop))
                if not hop.is_symlink():
                    break
                target = os.readlink(str(hop))
                hop = (hop.parent / target) if not os.path.isabs(target) \
                    else Path(target)
                # A relative target such as ../Frameworks/... would put '..'
                # in a literal the profile refuses: canonicalize the directory
                # part, keep the last component (it may itself be a symlink).
                if ".." in hop.parts:
                    hop = Path(os.path.realpath(hop.parent)) / hop.name
            libraries.add(str(real))
            break
    for extension in _extension_load_files(real, venv_root):
        try:
            roots.update(sandbox.executable_runtime_roots(extension))
            spellings = sandbox.executable_library_paths(extension)
        except BoundaryError:
            # A file that is not a loadable object links nothing and loads
            # nothing; a genuinely broken one resurfaces as the sandboxed
            # import/build failure (held/failed), never as a wider profile.
            continue
        for path in spellings:
            load = Path(path)
            if ".." in load.parts:
                # The same canonicalization the exec-chain walk applies.
                load = Path(os.path.realpath(str(load.parent))) / load.name
            libraries.add(str(load))
    result = {"roots": sorted(roots), "library_paths": sorted(libraries)}
    _RUNTIME_ROOTS_CACHE[key] = result
    return result


def helper_build_manifest(*, task_id, project_id, export_path, preparation, out_dir,
                          temp_dir, cache_dir, interpreter, runtime):
    """The version-1 ``component: "helper"`` access manifest for one
    sandboxed Graphify build (Task 7a).

    Read roots: the task's export (read-only), the preparation directory
    (the controller-materialized corpus copy the extractor actually reads)
    and the Graphify launch interpreter's measured roots
    (:func:`graphify_runtime_roots`: the realpath'd venv root when the
    interpreter is a venv — pyvenv.cfg and site-packages — plus the base
    interpreter's runtime roots). Write roots: exactly that build's staging
    (``out_dir``), temp and cache directories. Services: none — the
    structural extractor is offline. Every root inside the harness runtime
    is additionally listed in ``runtime_read_roots`` (the manifest's
    isolation rule), which is also why the whole runtime never opens: only
    these slices are readable. Pure: builds the dict, validates nothing
    (``sandbox.maintenance_command`` validates before launch)."""
    def real(path):
        return Path(os.path.realpath(str(path)))

    export, prep, out = real(export_path), real(preparation), real(out_dir)
    temp, cache = real(temp_dir), real(cache_dir)
    runtime_real = real(runtime)
    reads = sorted({*graphify_runtime_roots(interpreter)["roots"],
                    str(export), str(prep)})

    def inside_runtime(path):
        return runtime_real == path or runtime_real in path.parents

    return {"version": 1, "task_id": str(task_id), "project_id": str(project_id),
            "component": "helper",
            "read_roots": reads,
            "write_roots": sorted({str(out), str(temp), str(cache)}),
            "runtime_read_roots": sorted(path for path in reads if inside_runtime(Path(path))),
            "services": []}


def helper_launch(*, task_id, project_id, worktree, export_path, runtime, command,
                  source, out_dir, protected=None, canary_dir=None):
    """Wrap one Graphify build command in its sandboxed launch shape.

    Builds the helper manifest for this build (corpus parent = the
    preparation directory; temp and cache roots beside the build output),
    validates it and returns ``{"argv": [...], "env": {...}}`` — the
    ``sandbox-exec`` argv plus the TMPDIR pin inside the build's temp root.
    The read-isolation preflight runs inside ``sandbox.maintenance_command``
    BEFORE any launch; a host that cannot enforce the profile raises
    BoundaryError, which the caller records as a ``needs_setup`` hold —
    never an unsandboxed fallback. The manifest's write excuse inside the
    runtime is the graph staging area itself (``maintenance_storage``):
    nothing outside a preparation's staging/temp/cache is writable."""
    preparation = Path(source).parent
    temp, cache = preparation / "tmp", preparation / "cache"
    temp.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    staging = Path(os.path.realpath(graph.staging_area(runtime)))
    launch = graphify_runtime_roots(str(command[0]) if command else "/usr/bin/false")
    manifest = helper_build_manifest(task_id=task_id, project_id=project_id,
                                     export_path=export_path, preparation=preparation,
                                     out_dir=out_dir, temp_dir=temp, cache_dir=cache,
                                     interpreter=command[0] if command else "/usr/bin/false",
                                     runtime=runtime)
    if protected is None:
        protected = sorted({str(Path(worktree).expanduser().resolve())})
    argv = sandbox.maintenance_command(
        manifest, [str(part) for part in command],
        runtime=str(Path(os.path.realpath(str(runtime)))),
        protected=protected, canary_dir=canary_dir,
        maintenance_storage=str(staging),
        library_paths=launch["library_paths"])
    return {"argv": argv, "env": {"TMPDIR": str(temp) + os.sep}}



def _worktree_key(worktree):
    """The grouping identity of a worktree spelling: its realpath, like
    ``_same_worktree`` (the host's TMPDIR is a symlinked /var/folders path),
    so records naming one worktree through different spellings group
    together."""
    try:
        return os.path.realpath(str(worktree))
    except (OSError, ValueError):
        return os.path.normpath(str(worktree))


def graph_known_bindings(runtime: Path, repository_id, scope, limit=20):
    """Read-only listing of saved bindings for one repository+scope."""
    directory = runtime / "graphs" / BINDINGS_DIR_NAME
    found = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob("*.json")):
        try:
            binding = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(binding, dict):
            continue
        if (binding.get("repository") or {}).get("id") != repository_id or \
                (binding.get("scope") or {}).get("relative") != scope:
            continue
        found.append({
            "binding_id": binding.get("binding_id"),
            "graph_id": binding.get("graph_id"),
            "snapshot": binding.get("snapshot"),
            "tree": binding.get("tree"),
            "context": binding.get("context"),
            "captured_at": binding.get("captured_at"),
            "path": str(path),
        })
    found.sort(key=lambda entry: entry.get("captured_at") or 0, reverse=True)
    return found[:limit]


def graph_known_artifacts(runtime: Path, repository_id, scope, limit=20):
    """Read-only listing of published artifacts for one repository+scope."""
    directory = runtime / "graphs" / repository_id / scope_directory_name(scope)
    found = []
    if not directory.is_dir():
        return found
    for manifest_path in sorted(directory.glob("*/manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        graph = manifest.get("graph") or {}
        found.append({
            "graph_id": manifest.get("graph_id"),
            "created_at": manifest.get("created_at"),
            "node_count": graph.get("node_count"),
            "edge_count": graph.get("edge_count"),
            "path": str(manifest_path.parent),
        })
    found.sort(key=lambda entry: entry.get("created_at") or 0, reverse=True)
    return found[:limit]


def graph_retention_references(store):
    """The facts the retention rules need about who references each graph.

    Read-only controller half of the retention plan (A1): saved binding
    files, worker call specs carrying a ``graph`` record, retained jobs in
    the Store (their planning ``graph`` plus a pinned ``review_retry_graph``)
    and stage archives (``graphs`` and ``job_graph``). Returns a mapping of
    graph id to reference records for
    :func:`agent_harness.graph.retention_plan`:

    * ``binding`` records carry ``path`` and ``mtime`` (plus the document's
      ``captured_at``): a binding protects its graph while it is newer than
      the cutoff.
    * ``job`` records carry ``job_id`` and the job's ``status`` (plus the
      ``binding`` path the job pins): a job protects while it is neither
      completed nor cancelled.
    * ``call`` records carry ``call_id``, ``active`` (the state is one of the
      active call states) and ``ended_at`` — ``finished_at``, else the
      status file's mtime, else the call's ``created_at`` — plus the
      ``binding`` path the call pins: a call protects while active or ended
      less than ``--older-than`` days ago.
    * ``stage_archive`` records carry the archive's ``job_id`` (from
      ``stages/<job>/NNN.json``) and that job's ``job_status`` (``None`` when
      the Store retains no such job): an archive protects while its job is
      neither completed nor cancelled; an unknown job is history.
    * ``stage_binding`` records (Task 7b) carry the NEWEST stage binding per
      worktree (``where``, ``worktree``, ``task_id``): an accepted stage's
      checkpoint always protects — it is the graph the next dispatch
      reuses; superseded stage bindings are history and never collected.
    * ``snapshot`` records (Task 7b) carry the graph ids named by state
      snapshots of sessions that are still active.
    * ``maintenance_task`` records (Task 7b) carry the task id and state of
      unfinished refresh tasks whose recorded refresh already holds a graph
      id; a settled task protects nothing.

    Nothing here writes, locks or spawns, so the plan built from these facts
    can never change what it reports on.
    """
    from ...worker import ACTIVE
    runtime = store.root
    references = {}

    def add(graph_id, record):
        if isinstance(graph_id, str) and graph_id:
            references.setdefault(graph_id, []).append(record)

    def read_object(path):
        try:
            value = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def stamp(path):
        try:
            return Path(path).stat().st_mtime
        except OSError:
            return None

    for path in sorted((runtime / "graphs" / BINDINGS_DIR_NAME).glob("*.json")):
        document = read_object(path) or {}
        add(document.get("graph_id"),
            {"kind": "binding", "where": str(path), "path": str(path),
             "mtime": stamp(path), "captured_at": document.get("captured_at")})
    # Task 7b: the newest stage binding per worktree always protects.
    newest_stage_bindings = {}
    for record in read_stage_bindings(runtime):
        worktree = _worktree_key((record.get("worktree") or {}).get("root") or "")
        newest = newest_stage_bindings.get(worktree)
        if newest is None or (record.get("created_at") or 0) >= (newest.get("created_at") or 0):
            newest_stage_bindings[worktree] = record
    for record in newest_stage_bindings.values():
        add(record.get("graph_id"),
            {"kind": "stage_binding", "where": record.get("path"),
             "worktree": (record.get("worktree") or {}).get("root"),
             "task_id": record.get("task_id"),
             "binding": record.get("binding")})
    # Task 7b: state snapshots of sessions that are still active protect the
    # graphs they name (the current binding and any historical previous).
    try:
        snapshot_rows = store.db.execute(
            "SELECT p.snapshot_id, p.record, s.session_id, s.state "
            "FROM context_snapshots p JOIN context_sessions s USING(session_id)").fetchall()
    except sqlite3.Error:
        snapshot_rows = []
    for snapshot_id, record_text, session_id, session_state in snapshot_rows:
        try:
            record = json.loads(record_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        binding = record.get("graph_binding")
        named = []
        if isinstance(binding, dict):
            if binding.get("graph_id"):
                named.append(binding["graph_id"])
            previous = binding.get("previous")
            if isinstance(previous, dict) and previous.get("graph_id"):
                named.append(previous["graph_id"])
        for graph_id in named:
            add(graph_id, {"kind": "snapshot",
                           "where": f"snapshot {snapshot_id} of session {session_id}",
                           "session_id": session_id,
                           "session_active": session_state == "active"})
    # Task 7b: an unfinished refresh task protects the graph its recorded
    # refresh already holds (the bridge op can record one while queued).
    from ...maintenance import stage_refresh_tasks
    for task in stage_refresh_tasks(store):
        refresh = (task.get("artifacts") or {}).get("graph")
        if task["state"] not in ("queued", "running", "held") \
                or not isinstance(refresh, dict):
            continue
        add(refresh.get("graph_id"),
            {"kind": "maintenance_task", "where": f"task {task['task_id']}",
             "task_id": task["task_id"], "state": task["state"],
             "unfinished": True})
    jobs = {job.get("id"): job for job in store.jobs() if isinstance(job, dict)}
    for job in jobs.values():
        for key, label in (("graph", "graph"), ("review_retry_graph", "review_retry_graph")):
            if isinstance(job.get(key), dict):
                add(job[key].get("graph_id"),
                    {"kind": "job", "where": f"job {job.get('id')} ({label})",
                     "job_id": job.get("id"), "status": job.get("status"),
                     "binding": job[key].get("binding")})
    for path in sorted((runtime / "calls").glob("*/call.json")):
        spec = read_object(path) or {}
        graph = spec.get("graph")
        if not isinstance(graph, dict):
            continue
        status = read_object(path.parent / "status.json") or {}
        ended_at = status.get("finished_at")
        if ended_at is None:
            ended_at = stamp(path.parent / "status.json")
        if ended_at is None:
            ended_at = spec.get("created_at")
        if ended_at is None:
            ended_at = status.get("created_at")
        add(graph.get("graph_id"),
            {"kind": "call", "where": f"call {path.parent.name}",
             "call_id": path.parent.name, "state": status.get("state"),
             "active": status.get("state") in ACTIVE, "ended_at": ended_at,
             "binding": graph.get("binding")})
    for path in sorted((runtime / "stages").glob("*/*.json")):
        job_id = path.parent.name
        job_status = (jobs.get(job_id) or {}).get("status")
        archive = read_object(path) or {}
        for entry in archive.get("graphs") or []:
            if isinstance(entry, dict):
                add(entry.get("graph_id"),
                    {"kind": "stage_archive", "where": str(path), "job_id": job_id,
                     "job_status": job_status})
        if isinstance(archive.get("job_graph"), dict):
            add(archive["job_graph"].get("graph_id"),
                {"kind": "stage_archive", "where": str(path), "job_id": job_id,
                 "job_status": job_status})
    return references


