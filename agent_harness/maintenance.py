"""The maintenance queue, task records, immutable exports, task bridge and
the real Pi maintenance launch (Stage 5, Tasks 3b-1 + 3b-2).

Everything the controller needs around a maintenance task: the version-1
task record in an additive SQLite migration beside 2a's context tables,
mirrored into the 2a JSONL recovery mirror (task records AND mutation
claims) and restored by ``ContextStore.rebuild_from_jsonl``;
:class:`MaintenanceQueue` (deduplicating enqueue with the immutable export,
the per-project fcntl lock that NEVER touches the coding writer lock
``Folder.lock``, deadline/transient/quota outcome handling, crash
reconciliation); :class:`PiMaintenanceExecutor` — the production default
since Task 3b-2, launching the real Pi session inside the read-isolated
maintenance sandbox through ``sandbox.maintenance_command`` (private Pi
configuration inside the task's write root, the user's zai.key injected as
``ZAI_API_KEY`` and nowhere else, process-group deadline control, worker
quota/transient classification, a ``task.report`` required for success);
and :class:`MaintenanceBridge`, the task-local authenticated unix-socket
server the sandboxed extension speaks. A state change and its controller
event commit in one transaction.

Scope (spec s5-task3b2-maintenance-launch.md; Task 3c binds the memory):
:class:`ClaudeMemAdapter <agent_harness.memory.ClaudeMemAdapter>` — read-only,
loopback, never authority — is the memory backend behind the same bridge
(the queue's default picks it when claude-mem is healthy, else
:class:`UnavailableMemoryAdapter`), and the coding worker path is untouched.
"""
import fcntl
import glob
import hashlib
import hmac
import json
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .graph_bridge import graph
from . import memory
from . import sandbox
from .context import ContextStore, redact_payload, short
from .folder import Folder, FolderBusy, run_git
from .paths import cache_root
from .graph_bridge import (GraphStore, check_artifact, export_content_manifest,
                           stage_export_dir, staging_area, write_stage_binding)
from .graph_config import parse_graphify
from .graph_support import EXPORTS_DIR_NAME, STAGE_BINDING_SCHEMA, remove_frozen_tree
from .memory import ClaudeMemAdapter
from .providers import maintenance_outcome, pi_maintenance_argv
from .sandbox import UNIX_SOCKET_PATH_LIMIT, BoundaryError

#: Bump when the task schema below changes; the value lives in ``meta``.
MAINTENANCE_SCHEMA_VERSION = 1

#: The meta key holding :data:`MAINTENANCE_SCHEMA_VERSION`.
SCHEMA_VERSION_META = "maintenance_schema_version"

#: The outputs a maintenance task may request; Task 7 adds ``"graph"`` —
#: the stage's Graphify refresh, executed by the controller-side helper
#: (no Pi session, no model call).
ALLOWED_OUTPUTS = ("notes", "graph")

#: Task states; the queue drives ``queued -> running -> done|failed|held``.
QUEUED, RUNNING, DONE, FAILED, HELD = "queued", "running", "done", "failed", "held"
STATES = (QUEUED, RUNNING, DONE, FAILED, HELD)

#: The states whose source range a later enqueue for the same
#: (repository_id, worktree, session_id) scope continues from. A failed or
#: held task contributed nothing, so its range is offered again.
COVERING_STATES = (QUEUED, RUNNING, DONE)

#: The plan's controller defaults (config mirrors these).
DEFAULT_DEADLINE_SECONDS = 300
DEFAULT_TRANSIENT_RETRIES = 1

#: Where the production bridge binds its task-local socket (short paths keep
#: sun_path under the 104-byte limit). Tests and Task 3b-2 may inject their
#: own task-owned base directory.
BRIDGE_SOCKET_DIR = "/private/tmp"
BRIDGE_SOCKET_PREFIX = "amb"

#: Bridge protocol bounds: one JSON object per line, each direction capped.
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
#: ``task.report`` summaries are stored as artifacts of at most this size.
MAX_REPORT_BYTES = 8 * 1024

# Additive and idempotent, like every CREATE in Store.__init__ (2a's pattern):
# an older database simply gains the tables, and re-running changes nothing.
# maintenance_task_log is the append-only update log that makes a mutable
# task row mirrorable into the 2a JSONL mirror (sessions and events are
# immutable, tasks are not): every committed state change appends one row,
# the mirror exports rows above its cursor, and rebuild replays them in seq
# order (last write wins per task). maintenance_mutations is the per-task
# at-most-once guard for bridge mutations (PRIMARY KEY does the racing).
MAINTENANCE_SCHEMA_SQL = f"""
  CREATE TABLE IF NOT EXISTS maintenance_tasks (
    task_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    repository_id TEXT,
    source_range TEXT NOT NULL,
    accepted_snapshot TEXT,
    requested_outputs TEXT NOT NULL,
    access_manifest_hash TEXT,
    state TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    worker_session TEXT,
    artifacts TEXT NOT NULL,
    error TEXT,
    worktree TEXT,
    project_id TEXT,
    profile_digest TEXT,
    notes_sync TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
  );
  CREATE TABLE IF NOT EXISTS maintenance_task_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    record TEXT NOT NULL
  );
  CREATE TABLE IF NOT EXISTS maintenance_mutations (
    task_id TEXT NOT NULL,
    mutation_id TEXT NOT NULL,
    seen_at REAL NOT NULL,
    PRIMARY KEY (task_id, mutation_id)
  );
"""

#: The maintenance_tasks columns, in table order (what ``SELECT *`` returns).
TASK_COLUMNS = ("task_id", "schema_version", "session_id", "repository_id",
                "source_range", "accepted_snapshot", "requested_outputs",
                "access_manifest_hash", "state", "attempt", "worker_session",
                "artifacts", "error", "worktree", "project_id",
                "profile_digest", "notes_sync", "created_at", "updated_at")

#: Record fields stored as JSON blobs.
TASK_JSON_FIELDS = ("source_range", "requested_outputs", "worker_session",
                    "artifacts", "error")

#: The export files every task export carries, in the order they are written.
EXPORT_EVENT_FILE = "events.jsonl"
EXPORT_MANIFEST_FILE = "manifest.json"


def ensure_schema(store):
    """Create the maintenance tables when missing (idempotent) and record the
    schema version in ``meta``. Called by Store.__init__; safe to repeat."""
    with store.db:
        store.db.executescript(MAINTENANCE_SCHEMA_SQL)
    if store.meta(SCHEMA_VERSION_META) != MAINTENANCE_SCHEMA_VERSION:
        store.set_meta(SCHEMA_VERSION_META, MAINTENANCE_SCHEMA_VERSION)
    return MAINTENANCE_SCHEMA_VERSION


def _table_exists(store, name):
    row = store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _task_record(row):
    """One maintenance_tasks row as the record dict, JSON fields decoded."""
    record = dict(zip(TASK_COLUMNS, row))
    for field in TASK_JSON_FIELDS:
        record[field] = json.loads(record[field]) if record[field] is not None else None
    return record


def task_mirror_lines(store, after_id=0):
    """``(seq, encoded line)`` for task-log rows above `after_id`, in seq
    order; ``[]`` when the table does not exist yet (a store opened before
    this migration, or a fresh read-only status pass). A row whose record
    carries a ``mutation_id`` is a mutation claim (3b-2 carry-over): it
    mirrors as a ``maintenance_mutation`` line instead of a task record."""
    if not _table_exists(store, "maintenance_task_log"):
        return []
    rows = store.db.execute(
        "SELECT id, record FROM maintenance_task_log WHERE id>? ORDER BY id",
        (after_id,)).fetchall()
    lines = []
    for row in rows:
        record = json.loads(row[1])
        if isinstance(record.get("mutation_id"), str):
            lines.append((row[0], (json.dumps(
                {"record": "maintenance_mutation", "seq": row[0],
                 "task_id": record["task_id"], "mutation_id": record["mutation_id"]},
                sort_keys=True) + "\n").encode()))
        else:
            lines.append((row[0], (json.dumps({"record": "maintenance_task", "seq": row[0],
                                               **record}, sort_keys=True) + "\n").encode()))
    return lines


def max_task_log_id(store):
    if not _table_exists(store, "maintenance_task_log"):
        return 0
    return store.db.execute("SELECT COALESCE(MAX(id), 0) FROM maintenance_task_log").fetchone()[0]


def rebuild_tasks(store, lines):
    """Replay mirrored ``maintenance_task`` (and ``maintenance_mutation``)
    lines into the database.

    `lines` is every mirror line in file order; each task line carries the
    task-log ``seq`` and the full task record. Last write wins per task (the
    log is append-only, so file order is commit order), the task-log rows
    come back with their ids so the next export's cursor stays exact, and
    the replay is idempotent. Mutation lines restore their at-most-once
    claims (3b-2 carry-over). Returns how many task rows were restored."""
    if not lines:
        return 0
    restored = 0
    with store.db:
        for line in sorted(lines, key=lambda entry: entry["seq"]):
            if line.get("record") == "maintenance_mutation":
                store.db.execute(
                    "INSERT OR IGNORE INTO maintenance_mutations VALUES (?,?,?)",
                    (line.get("task_id"), line.get("mutation_id"), time.time()))
                store.db.execute(
                    "INSERT OR IGNORE INTO maintenance_task_log(id, task_id, record) "
                    "VALUES (?,?,?)",
                    (line["seq"], line.get("task_id"),
                     json.dumps({"task_id": line.get("task_id"),
                                 "mutation_id": line.get("mutation_id")}, sort_keys=True)))
                continue
            record = {column: line.get(column) for column in TASK_COLUMNS}
            existing = store.db.execute(
                "SELECT updated_at FROM maintenance_tasks WHERE task_id=?",
                (record["task_id"],)).fetchone()
            store.db.execute(
                f"INSERT OR REPLACE INTO maintenance_tasks ({','.join(TASK_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(TASK_COLUMNS))})",
                [json.dumps(record[column]) if column in TASK_JSON_FIELDS
                 and record[column] is not None else record[column]
                 for column in TASK_COLUMNS])
            store.db.execute(
                "INSERT OR IGNORE INTO maintenance_task_log(id, task_id, record) VALUES (?,?,?)",
                (line["seq"], record["task_id"], json.dumps(record, sort_keys=True)))
            if existing is None:
                restored += 1
    return restored


def default_adapter(cfg=None):
    """The memory adapter the queue uses by default: claude-mem when its
    local worker answers a loopback health probe (read-only; the adapter
    never writes), else the unavailable stand-in. A host configuration the
    loopback rule refuses is an unavailable backend, never an error."""
    if (getattr(cfg, "plugins", None) or {}).get("claude_mem", {}).get("enabled") is False:
        return UnavailableMemoryAdapter()
    try:
        adapter = ClaudeMemAdapter(cfg)
    except ValueError:
        return UnavailableMemoryAdapter()
    return adapter if adapter.health()["status"] == "ok" else UnavailableMemoryAdapter()


class UnavailableMemoryAdapter:
    """The stand-in memory adapter while claude-mem is not healthy (Task
    3c): every op reports ``{"status": "unavailable"}``; while this
    adapter is in use a task records ``notes_sync: "unavailable"`` and
    never marks its notes updated (only an adapter-confirmed revision may,
    and there is none)."""

    available = False
    name = "unavailable"

    def search(self, project, query, limit):
        return {"status": "unavailable"}

    def read(self, project, note_id):
        return {"status": "unavailable"}

    def write(self, project, note, expected_revision):
        return {"status": "unavailable"}


#: The Z.ai API is reached over TCP 443 (Seatbelt filters tcp by port only;
#: docs/SANDBOX_NOTES.md records why the service is port-scoped).
MAINTENANCE_ZAI_PORT = 443
#: macOS name resolution a Pi process needs to resolve the API host: the
#: system resolver socket. Declared as a unix service so connect(2) reaches
#: exactly it (measured shape recorded in docs/SANDBOX_NOTES.md).
MDNS_RESPONDER = "/private/var/run/mDNSResponder"
#: The maintenance storage subtree of the runtime that holds the per-project
#: pi-memory stores; the one write the runtime tolerates (sandbox.py's
#: maintenance_storage excuse).
MAINTENANCE_MEMORY_STORAGE = "pi-memory"
#: The environment names the maintenance session and its bridge need.
MAINT_SOCKET_ENV = "AGENT_MANAGER_MAINTENANCE_SOCKET"
MAINT_TOKEN_ENV = "AGENT_MANAGER_MAINTENANCE_TOKEN"
MAINT_TASK_ENV = "AGENT_MANAGER_MAINTENANCE_TASK"
#: Grace between SIGTERM and SIGKILL when the deadline kills the group.
DEADLINE_TERM_GRACE = 5.0


#: Bound on the .node addons measured for one Pi read root: a real install
#: ships a handful of platform prebuilds; more means something is wrong.
PI_ADDON_LIMIT = 32


def _pi_addon_roots(read_root):
    """Every runtime root of each .node addon under the resolved Pi read
    root (Pi's pi-tui ships platform prebuilds): measured with
    executable_runtime_roots so native modules load without widening the
    root set. Measured on the host (2026-11-08, Pi 1.5.0): every addon's
    roots already sit inside the release itself — see docs/SANDBOX_NOTES.md.
    Refuses (BoundaryError) past PI_ADDON_LIMIT rather than guessing.
    Only roots OUTSIDE the read root are returned: the read root itself
    already covers every addon inside it, and the measured fact (on this
    host every addon's roots sit inside the release) is recorded in
    docs/SANDBOX_NOTES.md."""
    roots, addons = [], 0
    for addon in Path(read_root).rglob("*.node"):
        addons += 1
        if addons > PI_ADDON_LIMIT:
            raise BoundaryError(f"more than {PI_ADDON_LIMIT} .node addons under {read_root}; "
                                f"refusing to measure an unbounded runtime")
        roots.extend(sandbox.executable_runtime_roots(str(addon)))
    covered = Path(read_root)
    return sorted({root for root in roots
                   if Path(root) != covered and covered not in Path(root).parents})


def _empty_launch_plan(missing):
    """The maintenance launch plan with every resolved piece absent and
    `missing` naming why. ONE shape for both maintenance_launch_plan's
    IntegrationError early return and its success-path initialization — the
    keys build_manifest indexes directly (pi_read_root, addon_roots, ...) can
    never drift between them (s5-pi-managed-install review round 2)."""
    return {"missing": list(missing),
            "node": None, "pi": None, "package_dir": None,
            "pi_layout": None, "pi_version": None, "pi_read_root": None,
            "pi_release_root": None, "pi_launcher": None, "addon_roots": [],
            "node_roots": [], "library_paths": [], "bundle": None,
            "maintenance_extension": None, "ponytail_extension": None,
            "pi_memory_extension": None, "memory_cli": None,
            "ponytail": False, "pi_memory": False}


def maintenance_launch_plan(cfg, runtime_root, project_root=None):
    """Resolve everything the Pi maintenance launch needs, once, or name the
    missing pieces.

    Returns ``{missing, node, pi, package_dir, pi_layout, pi_version,
    pi_read_root, pi_release_root, pi_launcher, addon_roots, node_roots,
    library_paths, bundle, maintenance_extension, ponytail_extension,
    pi_memory_extension, memory_cli, ponytail, pi_memory}``. ``missing``
    lists required runtime pieces that are not installed/configured. Optional
    plugins are omitted when unavailable. Resolution is deterministic: realpaths only, no environment
    reads beyond PATH lookup of the two binaries; the Pi package itself is
    resolved by providers.resolve_pi_package for BOTH installed layouts
    (s5-pi-managed-install), and `pi` is the realpath'd BUNDLE ENTRY (the
    executor runs node on it directly, bypassing the self-managed launcher:
    ~/.pi/agent/bin and the rest of ~/.pi are never read roots)."""
    from .integrations import MAINTENANCE_EXTENSION_BUNDLE, Integrations, IntegrationError

    missing = []
    pi = shutil.which(getattr(cfg, "pi_bin", None) or "pi")
    node = shutil.which("node")
    if not pi:
        missing.append("pi binary")
    if not node:
        missing.append("node binary")
    try:
        integrations = Integrations(cfg, Path(runtime_root))
        bundled = (integrations.maintenance_bundle(project_root) if project_root else
                   integrations.maintenance_bundle())
    except IntegrationError as exc:
        return _empty_launch_plan([f"maintenance integration bundle: {short(exc)}"])
    plan = _empty_launch_plan(sorted(set(missing)))
    plan.update(node=str(Path(node).resolve()) if node else None,
                bundle=bundled["bundle"],
                maintenance_extension=f"{bundled['bundle']}/{MAINTENANCE_EXTENSION_BUNDLE}",
                memory_cli=bundled["memory_cli"],
                ponytail=bundled["ponytail"], pi_memory=bundled["pi_memory"])
    if bundled["ponytail"]:
        plan["ponytail_extension"] = f"{bundled['bundle']}/ponytail/pi-extension/index.js"
    if bundled["pi_memory"]:
        plan["pi_memory_extension"] = f"{bundled['bundle']}/pi-memory/extensions/pi-memory/index.ts"
    if node and pi:
        try:
            from .providers import PiPackageError, resolve_pi_package
            try:
                resolved = resolve_pi_package(pi)
            except PiPackageError as exc:
                plan["missing"] = sorted(set(
                    plan["missing"] + [f"pi package: {short(exc)}"]))
            else:
                plan.update(pi=resolved["bundle_entry"],
                            package_dir=resolved["package_dir"],
                            pi_layout=resolved["layout"],
                            pi_version=resolved["version"],
                            pi_read_root=resolved["read_root"],
                            pi_release_root=resolved["release_dir"],
                            pi_launcher=resolved["launcher"])
            plan["node_roots"] = sandbox.executable_runtime_roots(str(Path(node).resolve()))
            plan["library_paths"] = sandbox.executable_library_paths(str(Path(node).resolve()))
            if plan["pi_read_root"]:
                plan["addon_roots"] = _pi_addon_roots(plan["pi_read_root"])
        except (BoundaryError, OSError) as exc:
            plan["missing"] = sorted(set(plan["missing"] + [f"node runtime roots: {short(exc)}"]))
    return plan


#: OpenSSL configuration and CA bundle that Homebrew node reads at startup
#: (measured on the host 2026-11-07: without them node exits "OpenSSL
#: configuration error ... fopen(/opt/homebrew/etc/openssl@3/openssl.cnf)").
#: Certificates are an allowed runtime read in the plan; only existing
#: directories are listed, realpath'd.
TLS_CONFIG_DIRS = ("/opt/homebrew/etc/openssl@3", "/opt/homebrew/etc/ca-certificates")
#: Homebrew node follows the current OpenSSL major (openssl@4 after the
#: 2026-11-09 upgrade), so every installed openssl@N config dir is listed.
TLS_CONFIG_GLOB = "/opt/homebrew/etc/openssl@*"


def tls_read_roots():
    candidates = {*TLS_CONFIG_DIRS, *glob.glob(TLS_CONFIG_GLOB)}
    return sorted({os.path.realpath(path) for path in candidates if os.path.isdir(path)})


def _terminate_group(proc, grace):
    """TERM the process group, then KILL after `grace` seconds, and join."""

    def kill(sig):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except OSError:
                pass

    kill(signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    kill(signal.SIGKILL)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass


def run_bounded(argv, *, env, cwd, stdin_text, stdout_path, stderr_path, deadline,
                on_spawn=None, term_grace=DEADLINE_TERM_GRACE):
    """Run argv as its own process group under a hard deadline (Task 3b-2's
    process control): `on_spawn(pid, started_at)` fires the moment the pid
    exists (so crash reconciliation records the CHILD, never the controller),
    the deadline is enforced by terminating the group — TERM, then KILL after
    `term_grace` seconds — and joining, not by measuring elapsed time alone.
    Output goes to files (the caller reads them after the join)."""
    with open(stdout_path, "w") as out, open(stderr_path, "w") as err:
        proc = subprocess.Popen([str(part) for part in argv], cwd=str(cwd),
                                stdin=subprocess.PIPE, stdout=out, stderr=err,
                                text=True, env=env, start_new_session=True)
        if on_spawn is not None:
            on_spawn(proc.pid, time.time())
        killed = False
        try:
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=max(0.0, float(deadline)))
            except subprocess.TimeoutExpired:
                killed = True
                _terminate_group(proc, term_grace)
        finally:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
    return {"pid": proc.pid, "returncode": proc.returncode, "killed": killed,
            "stdout_path": str(stdout_path), "stderr_path": str(stderr_path)}


class PiMaintenanceExecutor:
    """The production maintenance executor (Stage 5 Task 3b-2): launches the
    real Pi session inside the read-isolated maintenance sandbox.

    Private Pi configuration and session storage live inside the task's own
    write root (never the real ~/.pi); the only credential is the user's
    Pi auth.json ``zai.key`` value, read by the trusted controller and
    injected as ``ZAI_API_KEY`` — never in argv, a record, an event, a log or
    an artifact. Missing Pi, Node or the key holds the task with ``needs_setup``.
    Ponytail and pi-memory are optional."""

    def __init__(self, cfg, store, *, auth_path=None, canary_dir=None):
        self.cfg = cfg
        self.store = store
        self.auth_path = Path(auth_path).expanduser() if auth_path is not None \
            else Path.home() / ".pi" / "agent" / "auth.json"
        self.canary_dir = canary_dir
        self._plan = {}

    def launch_plan(self, project_root=None):
        """The executor's own resolved plan (its cfg, its store's runtime),
        computed once."""
        if project_root not in self._plan:
            self._plan[project_root] = maintenance_launch_plan(self.cfg, self.store.root, project_root)
        return self._plan[project_root]

    # -- credential -----------------------------------------------------

    def zai_key(self):
        """Only the ``zai.key`` value of the user's Pi auth.json, or None.
        The value is never logged, stored or echoed; a missing or unreadable
        file, or a zai entry without a key, is simply no key."""
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        entry = data.get("zai") if isinstance(data, dict) else None
        key = entry.get("key") if isinstance(entry, dict) else None
        return str(key) if isinstance(key, str) and key.strip() else None

    # -- the launch ------------------------------------------------------

    def run_bounded(self, *args, **kwargs):
        return run_bounded(*args, **kwargs)

    def __call__(self, task, manifest, bridge):
        from . import providers
        from .integrations import MAINTENANCE_PROMPT_RESOURCE

        queue = bridge.queue
        plan = self.launch_plan(task.get("worktree"))
        if plan["missing"]:
            return {"status": "held",
                    "error": {"kind": "needs_setup",
                              "missing": ", ".join(plan["missing"])}}
        key = self.zai_key()
        if not key:
            return {"status": "held",
                    "error": {"kind": "needs_setup",
                              "missing": "zai key in the user's Pi auth.json"}}
        task_id = task["task_id"]
        attempt = queue.attempt_root / task_id
        agent_dir = attempt / "pi-agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        (attempt / "sessions").mkdir(parents=True, exist_ok=True)
        settings = agent_dir / "settings.json"
        if not settings.exists():  # measured: argv+env carry everything (docs)
            settings.write_text("{}\n", encoding="utf-8")
            os.chmod(settings, 0o600)
        store_dir = queue.memory_store_dir(task)
        env = sandbox.maintenance_env(manifest, {"ZAI_API_KEY": key}, scratch=str(attempt))
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
        env.update({"PI_CODING_AGENT_DIR": str(agent_dir), "PI_OFFLINE": "1",
                    **({"PI_MEMORY_CLI": plan["memory_cli"], "PI_MEMORY_DIR": str(store_dir),
                        "PI_MEMORY_DB": str(store_dir / "memory.db")} if plan["pi_memory"] else {}),
                    **({"PONYTAIL_DEFAULT_MODE": "full"} if plan["ponytail"] else {}),
                    MAINT_SOCKET_ENV: str(bridge.path),
                    MAINT_TOKEN_ENV: bridge.token,
                    MAINT_TASK_ENV: task_id})
        argv = sandbox.maintenance_command(
            manifest, providers.pi_maintenance_argv(plan, attempt),
            runtime=queue.runtime, protected=queue.protected_paths(task),
            canary_dir=self.canary_dir, library_paths=plan["library_paths"],
            maintenance_storage=queue.maintenance_storage_root,
            pi_release_root=plan.get("pi_release_root"))
        try:
            prompt = MAINTENANCE_PROMPT_RESOURCE.read_text(encoding="utf-8")
        except OSError as exc:
            return {"status": "held",
                    "error": {"kind": "needs_setup",
                              "missing": f"maintenance prompt resource: {short(exc)}"}}
        result = self.run_bounded(
            argv, env=env, cwd=str(attempt), stdin_text=prompt,
            stdout_path=attempt / "pi-stdout.jsonl", stderr_path=attempt / "pi-stderr.log",
            deadline=queue.deadline_seconds,
            on_spawn=lambda pid, started: queue.note_child(task_id, pid, started))
        raw = Path(result["stdout_path"]).read_text(errors="replace")
        err = Path(result["stderr_path"]).read_text(errors="replace")
        if result["killed"]:
            return {"status": "failed", "failure": {"kind": "transient"},
                    "message": "the maintenance deadline terminated the session"}
        outcome = providers.maintenance_outcome(raw, err, result["returncode"],
                                                model="glm-5.3",
                                                timezone=getattr(self.cfg, "timezone", None))
        if outcome.get("status") != "ok":
            return outcome
        record = queue.task(task_id)
        if not ((record or {}).get("artifacts") or {}).get("task_report"):
            return {"status": "failed",
                    "error": {"kind": "no_report"},
                    "message": "the session ended without a task.report"}
        if outcome.get("usage") is not None:
            queue.record_usage(task_id, outcome["usage"])
        return {"status": "done"}


#: How far a ps-reported process start time may sit before the recorded
#: owner started_at and still be the same process: ps reports whole seconds.
OWNER_START_TOLERANCE = 5.0


def _parse_etime(text):
    """Seconds of elapsed time from one `ps -o etime=` value
    (``SS``, ``MM:SS``, ``HH:MM:SS`` or ``D-HH:MM:SS``), or ValueError."""
    days, _, rest = text.strip().partition("-")
    seconds = 0.0
    for part in rest.split(":"):
        seconds = seconds * 60 + float(part)
    return float(days) * 86400 + seconds if days else seconds


def owner_alive(pid, task_id=None, started_at=None):
    """Whether the process that owns a running attempt still exists.

    Identity never comes from argv containment alone: the pid 3b-1 records
    is the CONTROLLER's own (its command line never names the task), so that
    case is answered directly — the controller asking is alive by
    definition, and ps is not consulted at all. A foreign pid (Task 3b-2's
    launched subprocess) is probed by signal; ps then disambiguates a
    recycled pid two ways — an argv that names the attempt, or a process
    start time that demonstrably PREDATES the recorded `started_at` (an
    owner's process cannot predate its own recording). ps is optional (a
    sandboxed controller may not run it at all, AM-010), and every
    uncertain answer — ps denied, output unparseable, no usable start time —
    counts the owner ALIVE: reconciling a live owner is the destructive
    error, a stuck one merely waits.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True  # the controller itself owns the attempt (3b-1's shape)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    try:
        listing = subprocess.run(["ps", "-p", str(pid), "-o", "command=", "-o", "etime="],
                                 capture_output=True, text=True).stdout
    except OSError:
        return True
    lines = [line for line in listing.splitlines() if line.strip()]
    if not lines:
        return True  # ps answered nothing usable for this pid
    command, _, elapsed = lines[-1].rstrip().rpartition(" ")
    if task_id and task_id in lines[-1]:
        return True  # the process names its attempt (3b-2's launch shape)
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool) and started_at > 0:
        try:
            started = time.time() - _parse_etime(elapsed)
        except ValueError:
            return True
        return started >= started_at - OWNER_START_TOLERANCE
    return True


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


EXTENSION_FILE_LIMIT = 400
_RUNTIME_ROOTS_CACHE: dict[str, dict] = {}


def _graph_helper():
    from .graph_bridge import _loaded_backend
    helper = _loaded_backend().helper
    helper.EXTENSION_FILE_LIMIT = EXTENSION_FILE_LIMIT
    helper._RUNTIME_ROOTS_CACHE = _RUNTIME_ROOTS_CACHE
    return helper


def _extension_load_files(*args, **kwargs):
    return _graph_helper()._extension_load_files(*args, **kwargs)


def graphify_runtime_roots(*args, **kwargs):
    return _graph_helper().graphify_runtime_roots(*args, **kwargs)


def helper_build_manifest(*args, **kwargs):
    return _graph_helper().helper_build_manifest(*args, **kwargs)


def helper_launch(*args, **kwargs):
    return _graph_helper().helper_launch(*args, **kwargs)


def task_export_retryable(task, retries) -> bool:
    """Whether a settled graph task can still be retried, so its frozen
    export must survive (Task 7b): a held task waits on a setup fact the
    manager can fix, and a failed task stays retryable while attempts
    remain in the queue's transient budget (an exact repeat acceptance
    reuses it, attempt-counted). The ONE shared predicate (7b review
    carry-over): the queue's settle path and the retention plan's export
    sweep compute this fact here, never in private copies."""
    if task["state"] == HELD:
        return True
    return task["state"] == FAILED and task["attempt"] <= retries


def stage_export_retention(cfg, store) -> dict:
    """The stage-export facts the retention plan's sweep needs (Task 7b):
    per export directory name (the task id) whether its task still protects
    it — unfinished, or settled and retryable under the queue's transient
    budget (:func:`task_export_retryable`, the same fact
    ``MaintenanceQueue._task_export_retryable`` uses). Read-only; a store
    without the maintenance tables has no exports to name."""
    retries = max(0, int(getattr(cfg, "maintenance_transient_retries",
                                 DEFAULT_TRANSIENT_RETRIES) or 0))
    facts = {}
    for task in stage_refresh_tasks(store):
        settled = isinstance((task.get("artifacts") or {}).get("graph"), dict)
        if task["state"] in (QUEUED, RUNNING) or not settled:
            protected = True
        else:
            protected = task_export_retryable(task, retries)
        facts[task["task_id"]] = {"state": task["state"], "protected": protected}
    return facts


def stage_refresh_tasks(store):
    """Every accepted-stage refresh task, oldest first (read-only; Task 7b's
    reporting and protection readers — restore's graph_binding and the
    retention collector). Creates nothing; an unmigrated store simply has
    no tasks."""
    if not _table_exists(store, "maintenance_tasks"):
        return []
    tasks = (_task_record(row) for row in store.db.execute(
        "SELECT * FROM maintenance_tasks ORDER BY created_at, task_id").fetchall())
    return [task for task in tasks if task["requested_outputs"] == ["graph"]]


class MaintenanceQueue:
    """The durable maintenance queue over one existing store.

    The store owns durability; this class owns the task records (enqueue
    scoping and dedup, the immutable export, the per-project launch lock,
    deadline/retry/quota policy, crash reconciliation), each state change
    committing together with its controller event on the task's session. It
    never acquires the coding writer lock (``Folder.lock``): maintenance
    reads an immutable export, never the live checkout.
    """

    def __init__(self, cfg, store, *, executor=None, adapter=None,
                bridge_dir=None, reconcile=True, graph_store_factory=None):
        self.cfg = cfg
        self.store = store
        self.contexts = ContextStore(store)
        self.runtime = store.root
        ensure_schema(store)
        self.executor = executor if executor is not None else PiMaintenanceExecutor(cfg, store)
        self.adapter = adapter if adapter is not None else default_adapter(cfg)
        self.bridge_dir = bridge_dir if bridge_dir is not None else BRIDGE_SOCKET_DIR
        self.graph_store_factory = graph_store_factory
        self._active_bridge = None
        self._launch_plan = {}
        if reconcile:
            self.reconcile_crashes()

    # -- configuration --------------------------------------------------

    def _adapter_for(self, task):
        from .plugins import resolve_plugins
        enabled = resolve_plugins(self.cfg, task.get("worktree"))["claude_mem"]["enabled"]
        if not enabled and getattr(self.adapter, "name", None) == "claude-mem":
            return UnavailableMemoryAdapter()
        globally_disabled = (getattr(self.cfg, "plugins", None) or {}).get("claude_mem", {}).get("enabled") is False
        if enabled and globally_disabled and isinstance(self.adapter, UnavailableMemoryAdapter):
            adapter = getattr(self, "_project_memory_adapter", None)
            if adapter is None:
                try:
                    candidate = ClaudeMemAdapter(self.cfg)
                    adapter = candidate if candidate.health()["status"] == "ok" else UnavailableMemoryAdapter()
                except ValueError:
                    adapter = UnavailableMemoryAdapter()
                self._project_memory_adapter = adapter
            return adapter
        return self.adapter

    @property
    def deadline_seconds(self):
        return max(0.0, float(getattr(self.cfg, "maintenance_deadline_seconds",
                                      DEFAULT_DEADLINE_SECONDS)))

    @property
    def transient_retries(self):
        return max(0, int(getattr(self.cfg, "maintenance_transient_retries",
                                  DEFAULT_TRANSIENT_RETRIES)))

    @property
    def lock_dir(self):
        configured = getattr(self.cfg, "maintenance_lock_dir", None)
        return Path(configured).expanduser() if configured \
            else self.runtime / "maintenance" / "locks"

    @property
    def exports_dir(self):
        return self.runtime / "maintenance" / "exports"

    @property
    def graph_exports_dir(self):
        """Durable stage exports inside the runtime's graph staging area
        (Task 7a): ``<runtime>/graphs/.staging/exports/`` — the only place an
        export record's export_path may point, and outside the stale-staging
        sweep so a queued refresh survives cleanup. ``graph.stage_export_dir``
        is the one path source."""
        return staging_area(self.runtime) / EXPORTS_DIR_NAME

    @property
    def maintenance_storage_root(self):
        """The maintenance storage subtree holding the per-project pi-memory
        stores — the one write the runtime tolerates (sandbox.py's
        ``maintenance_storage`` excuse; see docs/SANDBOX_NOTES.md)."""
        return str(Path(os.path.realpath(self.runtime / "maintenance" / MAINTENANCE_MEMORY_STORAGE)))

    def memory_store_dir(self, task):
        """The task's project's isolated pi-memory store: an existing,
        realpath'd directory inside the maintenance storage, never the global
        pi-memory directory and never another project's store."""
        store = Path(self.maintenance_storage_root) / self._storage_project(task["project_id"])
        store.mkdir(parents=True, exist_ok=True)
        return Path(os.path.realpath(store))

    def launch_plan(self, project_root=None):
        """The resolved Pi launch plan, computed once per queue (deterministic
        realpaths; Task 3b-2)."""
        if project_root not in self._launch_plan:
            self._launch_plan[project_root] = maintenance_launch_plan(self.cfg, self.runtime, project_root)
        return self._launch_plan[project_root]

    @property
    def attempt_root(self):
        """Task-owned attempt scratch, outside every repository and outside
        the runtime (a manifest write root may never reach either)."""
        scratch = getattr(self.cfg, "scratch_dir", None)
        base = Path(scratch).expanduser().resolve() if scratch else (cache_root() / "scratch").resolve()
        return base / "maintenance"

    def project_lock_path(self, project_id):
        return self.lock_dir / f"{hashlib.sha256(project_id.encode()).hexdigest()[:16]}.lock"

    # -- records --------------------------------------------------------

    def task(self, task_id):
        row = self.store.db.execute(
            "SELECT * FROM maintenance_tasks WHERE task_id=?", (task_id,)).fetchone()
        return _task_record(row) if row else None

    def tasks(self):
        rows = self.store.db.execute(
            "SELECT * FROM maintenance_tasks ORDER BY created_at, task_id").fetchall()
        return [_task_record(row) for row in rows]

    def _insert(self, record):
        """Insert a new task with its queued event, in one transaction."""
        with self.store.db:
            self.store.db.execute(
                f"INSERT INTO maintenance_tasks ({','.join(TASK_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(TASK_COLUMNS))})",
                [self._value(record, column) for column in TASK_COLUMNS])
            cursor = self.store.db.execute(
                "INSERT INTO maintenance_task_log(task_id, record) VALUES (?,?)",
                (record["task_id"], json.dumps(record, sort_keys=True)))
            self._task_event(record, cursor.lastrowid, reason=None)
        self.contexts.export()
        return record

    def _value(self, record, column):
        value = record[column]
        return json.dumps(value) if column in TASK_JSON_FIELDS and value is not None else value

    def _transition(self, task_id, reason=None, **updates):
        """Apply one committed state change to a task.

        The row update, its append-only log row and the controller event on
        the task's session commit in ONE transaction, so a state is never
        visible without its event and a replayed emission deduplicates by the
        deterministic event id (session, task, log seq)."""
        with self.store.db:
            row = self.store.db.execute(
                "SELECT * FROM maintenance_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown maintenance task {task_id}")
            record = _task_record(row)
            record.update(updates)
            if record["state"] not in STATES:
                raise ValueError(f"Unknown maintenance task state: {record['state']!r}")
            record["updated_at"] = time.time()
            self.store.db.execute(
                f"INSERT OR REPLACE INTO maintenance_tasks ({','.join(TASK_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(TASK_COLUMNS))})",
                [self._value(record, column) for column in TASK_COLUMNS])
            cursor = self.store.db.execute(
                "INSERT INTO maintenance_task_log(task_id, record) VALUES (?,?)",
                (task_id, json.dumps(record, sort_keys=True)))
            self._task_event(record, cursor.lastrowid, reason)
        self.contexts.export()
        return record

    def _task_event(self, record, log_id, reason):
        """The controller event for one committed change, inside the caller's
        transaction (the same shape ``ContextStore.append_event`` writes)."""
        session_id = record["session_id"]
        if self.contexts.session(session_id) is None:
            return None  # a damaged store: the state change still commits
        payload = {"task_id": record["task_id"], "state": record["state"],
                   "attempt": record["attempt"], "source_range": record["source_range"]}
        if reason:
            payload["reason"] = reason
        event_id = f"{session_id}:maintenance_task:{record['task_id']}:{log_id}"
        for _ in range(5):
            last = self.store.db.execute(
                "SELECT seq FROM context_events WHERE session_id=?"
                " ORDER BY seq DESC LIMIT 1", (session_id,)).fetchone()
            seq = last[0] + 1 if last else 1
            # A SAVEPOINT, never rollback(): the caller's transaction also
            # carries the task row change, and an event conflict must cost
            # the event only (3b-1 review carry-over (a)).
            self.store.db.execute("SAVEPOINT maintenance_task_event")
            try:
                self.store.db.execute(
                    "INSERT INTO context_events (session_id, seq, schema_version, event_id,"
                    " job_id, kind, source, source_cursor, authority, timestamp, payload,"
                    " artifact_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (session_id, seq, 1, event_id, None, "maintenance_task", "controller",
                     None, True, time.time(),
                     json.dumps(redact_payload(payload)), None))
                self.store.db.execute("RELEASE maintenance_task_event")
                return seq
            except sqlite3.IntegrityError:
                self.store.db.execute("ROLLBACK TO maintenance_task_event")
                self.store.db.execute("RELEASE maintenance_task_event")
        return None

    # -- enqueue --------------------------------------------------------

    @staticmethod
    def _project_id(worktree):
        """The memory project identity of one worktree: claude-mem's OWN
        name for the checkout (its path rule — ``<parent>/<leaf>`` for a
        linked worktree), so the controller binds exactly the project
        claude-mem files this worktree's observations under, and two
        worktrees of one repository stay separate projects. One maintenance
        task runs per project."""
        return memory.claude_mem_project(worktree)

    @staticmethod
    def _storage_project(project_id):
        """The single path component naming a project's isolated store: the
        claude-mem project name may carry ``/`` (parent/leaf); storage
        paths never do."""
        return "mp-" + hashlib.sha256(str(project_id).encode("utf-8")).hexdigest()[:12]

    def enqueue(self, session_id, *, through_seq, snapshot=None, outputs=("notes",)):
        """Queue the session's events through `through_seq` for maintenance.

        The session must exist, `through_seq` must not exceed its last event,
        and `outputs` must be a non-empty subset of :data:`ALLOWED_OUTPUTS`.
        `from_seq` continues from the highest through_seq already
        queued/running/done in the same (repository_id, worktree, session_id)
        scope; a request fully covered by an existing task returns that task
        with ``"deduplicated": true`` and creates nothing, a partly covered
        one creates a task for the uncovered remainder only. Enqueue also
        writes the task's immutable export and records its digests.
        """
        session = self.contexts.session(session_id)
        if session is None:
            raise ValueError(f"Unknown context session {session_id}")
        if isinstance(through_seq, bool) or not isinstance(through_seq, int) or through_seq < 1:
            raise ValueError("through_seq must be a positive whole number")
        last = self.contexts.event_stats(session_id).get("last_seq") or 0
        if through_seq > last:
            raise ValueError(f"through_seq {through_seq} exceeds the session's last event {last}")
        if not outputs or not set(outputs) <= set(ALLOWED_OUTPUTS):
            raise ValueError(f"outputs must be a non-empty subset of {ALLOWED_OUTPUTS}")
        if "graph" in outputs:
            # A graph output needs the accepted-stage export record only
            # enqueue_stage builds (Task 7a); the notes path never creates one.
            raise ValueError("graph tasks are created by enqueue_stage, not enqueue")
        worktree = session.get("worktree")
        if not isinstance(worktree, str) or not worktree.strip():
            raise ValueError("the session names no worktree; a maintenance task is scoped to one")
        repository_id = session.get("repository_id")
        scope = [existing for existing in self.tasks()
                 if existing["session_id"] == session_id
                 and existing["worktree"] == worktree
                 and existing["repository_id"] == repository_id
                 and existing["state"] in COVERING_STATES]
        highest = max((existing["source_range"]["through_seq"] for existing in scope), default=0)
        if through_seq <= highest:
            # Fully covered: the task whose range holds the request's tail.
            covering = [existing for existing in scope
                        if existing["source_range"]["from_seq"] <= through_seq
                        <= existing["source_range"]["through_seq"]]
            task = max(covering or scope, key=lambda entry: entry["source_range"]["through_seq"])
            return {**task, "deduplicated": True}
        from_seq = highest + 1
        now = time.time()
        record = {"schema_version": MAINTENANCE_SCHEMA_VERSION,
                  "task_id": "mt-" + uuid.uuid4().hex[:10],
                  "session_id": session_id, "repository_id": repository_id,
                  "source_range": {"from_seq": from_seq, "through_seq": through_seq},
                  "accepted_snapshot": str(snapshot) if snapshot is not None else None,
                  "requested_outputs": sorted(set(outputs)),
                  "access_manifest_hash": None, "state": QUEUED, "attempt": 0,
                  "worker_session": None, "artifacts": {}, "error": None,
                  "worktree": worktree,
                  "project_id": self._project_id(worktree),
                  "profile_digest": None,
                  "notes_sync": None, "created_at": now, "updated_at": now}
        record["artifacts"] = self._write_export(record)
        return self._insert(record)

    def _write_export(self, record):
        """The task's immutable export: the session's events in the range as
        ``events.jsonl`` plus a ``manifest.json`` listing each file's sha256
        and size. Regular files only, mode 0o444, directory 0o555, no
        symlinks; the live checkout is never exported."""
        export = self.exports_dir / record["task_id"]
        export.mkdir(parents=True, exist_ok=True)
        source = record["source_range"]
        events = self.contexts.events_after(record["session_id"], source["from_seq"] - 1,
                                            source["through_seq"] - source["from_seq"] + 1)
        content = "".join(json.dumps(event, sort_keys=True) + "\n" for event in events)
        files = {}

        def write(name, text):
            data = text.encode("utf-8")
            if not (export / name).exists():
                temporary = export / f"{name}.tmp"
                temporary.write_bytes(data)
                os.chmod(temporary, 0o444)
                os.replace(temporary, export / name)
            files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

        write(EXPORT_EVENT_FILE, content)
        manifest = {"schema_version": 1, "task_id": record["task_id"],
                    "session_id": record["session_id"], "source_range": source,
                    "files": [{"path": EXPORT_EVENT_FILE, **files[EXPORT_EVENT_FILE]}]}
        write(EXPORT_MANIFEST_FILE, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.chmod(export, 0o555)
        return {"export": {"path": str(export), "files": files}}

    # -- accepted-stage refresh (Task 7a) ---------------------------------

    @staticmethod
    def _same_checkout(first, second):
        """Whether two worktree spellings name the same place (realpaths —
        the host's TMPDIR is a symlinked /var/folders path)."""
        try:
            return os.path.realpath(str(first)) == os.path.realpath(str(second))
        except (OSError, ValueError):
            return str(first) == str(second)

    @staticmethod
    def _freeze_export(export: Path) -> None:
        """Make a finished export immutable: files 0o444, directories 0o555
        (bottom-up, so the walker can still descend while it freezes)."""
        for directory, directories, files in os.walk(export, topdown=False,
                                                     followlinks=False):
            for name in files:
                path = Path(directory) / name
                if not path.is_symlink():
                    os.chmod(path, 0o444)
            for name in directories:
                path = Path(directory) / name
                if not path.is_symlink():
                    os.chmod(path, 0o555)
        os.chmod(export, 0o555)

    def _same_stage_task(self, existing, repository_id, worktree, stage_id, snapshot):
        """Whether one existing task is the exact same accepted stage refresh
        (repository, worktree, stage id, accepted snapshot) as the enqueue in
        progress — the deduplication and the failed/held reuse key."""
        return (existing["requested_outputs"] == ["graph"]
                and existing.get("repository_id") == repository_id
                and self._same_checkout(existing.get("worktree"), worktree)
                and (existing["artifacts"].get("stage") or {}).get("stage_id") == stage_id
                and existing.get("accepted_snapshot") == snapshot)

    def _freeze_stage_export(self, folder, snapshot, stage_id, export, repository_id):
        """(Re)freeze one accepted snapshot's immutable export under the brief
        repository lock. Returns the export artifact block (path, files,
        record), or a ``{"status": ...}`` dict (``folder_busy`` or
        ``export_failed``) — never raises past the lock."""
        try:
            tree = folder.tree(snapshot)
        except RuntimeError as exc:
            raise ValueError(f"unknown accepted commit {snapshot}: {exc}") from exc
        try:
            lock_fd = folder.lock(self.runtime / "locks",
                                  f"stage-graph-export:{stage_id}")
        except FolderBusy as exc:
            return {"status": "folder_busy", "holder": exc.holder}
        try:
            if export.exists():
                # A reused settled task may still hold its frozen export (a
                # held task, or one the queue had no chance to release).
                remove_frozen_tree(export)
            export.mkdir(parents=True, exist_ok=True)
            try:
                folder.export_snapshot(snapshot, export)
                manifest = export_content_manifest(export)
                self._freeze_export(export)
            except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
                remove_frozen_tree(export)
                return {"status": "export_failed", "reason": short(str(exc))}
        finally:
            os.close(lock_fd)
        now = time.time()
        files = {relative: {"sha256": digest, "size": (export / relative).stat().st_size}
                 for relative, digest in sorted(manifest.items())}
        return {"path": str(export), "files": files,
                "record": {
                    "repository_id": repository_id,
                    "scope": ".",
                    "snapshot": snapshot,
                    "tree": tree,
                    "export_path": str(export),
                    "manifest": manifest,
                    "captured_at": now,
                    "repository_root": str(folder.root),
                    "common_dir": str(folder.common_dir),
                    "worktree_root": str(folder.root),
                    "git_dir": str(folder.git_dir),
                }}

    def enqueue_stage(self, session_id, stage_id, accepted_snapshot, through_seq):
        """Queue one accepted stage's Graphify refresh (Task 7a).

        Creates (or deduplicates by repository/worktree/stage/snapshot) a
        task with ``requested_outputs: ["graph"]`` holding the export record
        of the accepted snapshot. The export is taken under the BRIEF
        repository lock — the same lock worker calls and ``graph prepare``
        take — and the lock is released before this returns, long before any
        build runs. An exact repeat acceptance of a FAILED or HELD task
        reuses that task instead of creating a new one (7a-review carry-over):
        the task is requeued with its attempt count kept and a fresh export,
        so a fixed setup fact or a rebuilt extractor reuses the record rather
        than duplicating it. Returns the queued task record, ``{...,
        "deduplicated": True}`` for an exact repeat, or a ``{"status": ...}``
        status dict (``folder_busy``) when a coding worker holds the
        repository."""
        session = self.contexts.session(session_id)
        if session is None:
            raise ValueError(f"Unknown context session {session_id}")
        if not isinstance(stage_id, str) or not stage_id.strip() or len(stage_id) > 256:
            raise ValueError("stage_id must be a non-empty string of at most 256 characters")
        if not isinstance(accepted_snapshot, str) or not accepted_snapshot.strip():
            raise ValueError("accepted_snapshot must be a commit id")
        if isinstance(through_seq, bool) or not isinstance(through_seq, int) or through_seq < 1:
            raise ValueError("through_seq must be a positive whole number")
        last = self.contexts.event_stats(session_id).get("last_seq") or 0
        if through_seq > last:
            raise ValueError(f"through_seq {through_seq} exceeds the session's last event {last}")
        worktree = session.get("worktree")
        if not isinstance(worktree, str) or not worktree.strip():
            raise ValueError("the session names no worktree; a maintenance task is scoped to one")
        if self.graph_store_factory is None:
            from . import graph_bridge
            backend = graph_bridge.ensure(self.cfg, worktree)
            if backend is None:
                raise ValueError("graphify is disabled (plugins.graphify.enabled)")
        repository_id = session.get("repository_id")
        stage_id, snapshot = stage_id.strip(), accepted_snapshot.strip()
        for existing in self.tasks():
            if existing["state"] not in COVERING_STATES \
                    or not self._same_stage_task(existing, repository_id, worktree,
                                                 stage_id, snapshot):
                continue
            return {**existing, "deduplicated": True}
        try:
            folder = Folder(worktree)
        except (ValueError, OSError) as exc:
            raise ValueError(f"the session's worktree is unavailable: {exc}") from exc
        # The exact repeat of a failed or held refresh reuses that task
        # (attempt-counted): its record is requeued with a fresh export.
        for existing in self.tasks():
            if existing["state"] not in (FAILED, HELD) \
                    or not self._same_stage_task(existing, repository_id, worktree,
                                                 stage_id, snapshot):
                continue
            export = self._freeze_stage_export(folder, snapshot, stage_id,
                                               Path(existing["artifacts"]["export"]["path"]),
                                               repository_id)
            if "status" in export:
                return export
            artifacts = dict(existing["artifacts"])
            artifacts["export"] = export
            artifacts.pop("graph", None)  # requeued: the refresh is pending again
            record = self._transition(existing["task_id"], state=QUEUED, error=None,
                                      worker_session=None,
                                      source_range={**existing["source_range"],
                                                    "through_seq": through_seq},
                                      artifacts=artifacts,
                                      reason="repeat_acceptance")
            return {**record, "deduplicated": True}
        task_id = "mt-" + uuid.uuid4().hex[:10]
        export = stage_export_dir(self.runtime, task_id)
        frozen = self._freeze_stage_export(folder, snapshot, stage_id, export, repository_id)
        if "status" in frozen:
            return frozen
        now = time.time()
        record = {"schema_version": MAINTENANCE_SCHEMA_VERSION,
                  "task_id": task_id,
                  "session_id": session_id, "repository_id": repository_id,
                  "source_range": {"from_seq": 1, "through_seq": through_seq},
                  "accepted_snapshot": snapshot,
                  "requested_outputs": ["graph"],
                  "access_manifest_hash": None, "state": QUEUED, "attempt": 0,
                  "worker_session": None, "error": None,
                  "worktree": worktree,
                  "project_id": self._project_id(worktree),
                  "profile_digest": None,
                  "notes_sync": None, "created_at": now, "updated_at": now,
                  "artifacts": {
                      "stage": {"stage_id": stage_id},
                      "export": frozen,
                  }}
        return self._insert(record)

    # -- run ------------------------------------------------------------

    def protected_paths(self, task):
        """The paths no maintenance session for this task may reach: the
        repository root and every git worktree of it (the live checkouts),
        the real ``~/.pi`` (credentials and the user's Pi state), the global
        pi-memory directory (other projects' memories live there), and every
        OTHER project's maintenance store. The runtime is protected
        separately by the manifest's runtime rule."""
        root = Path(task["worktree"]).expanduser()
        paths = {str(root.resolve()), str((Path.home() / ".pi").resolve())}
        try:
            listing = run_git(root, "worktree", "list", "--porcelain")
            for line in listing.splitlines():
                if line.startswith("worktree "):
                    paths.add(str(Path(line[len("worktree "):]).expanduser().resolve()))
        except (RuntimeError, OSError, ValueError):
            pass  # the root alone is still protected
        memory_dir = getattr(self.cfg, "memory_dir", None)
        if memory_dir:
            paths.add(str(Path(memory_dir).expanduser().resolve()))
        storage = Path(self.maintenance_storage_root)
        if storage.is_dir():
            own = self._storage_project(task["project_id"])
            for entry in storage.iterdir():
                if entry.is_dir() and entry.name != own:
                    paths.add(str(Path(os.path.realpath(entry))))
        return sorted(paths)

    def build_manifest(self, task):
        """The version-1 access manifest for one attempt of `task` (the Pi
        component, Task 3b-2).

        Reads: the task's immutable export (a slice of the runtime, so it
        travels as a runtime read root) and the task-owned attempt scratch.
        Writes: the scratch and the project's isolated pi-memory store (inside
        the runtime's maintenance storage — the one tolerated write).
        Runtime reads: the export plus every measured root the resolved launch
        needs (node's linked-library roots, the Pi read root the resolver
        named — the realpath'd release directory of a self-managed install,
        whose .node addons are measured too — and the pinned maintenance
        bundle). Services: the attempt's bridge socket, TCP 443 for the Z.ai
        API, and the system resolver socket name resolution needs. Always
        freshly built — the worker can neither supply nor modify it."""
        bridge = self._active_bridge
        socket_path = bridge.path if bridge is not None else \
            Path(os.path.realpath(self.bridge_dir)) / f"{BRIDGE_SOCKET_PREFIX}-{task['task_id']}" / "bridge.sock"
        attempt = self.attempt_root / task["task_id"]
        attempt.mkdir(parents=True, exist_ok=True)
        export = task["artifacts"].get("export", {}).get("path")
        if not export:
            raise ValueError(f"Task {task['task_id']} has no export to read")
        plan = self.launch_plan(task.get("worktree"))
        attempt = str(attempt.resolve())
        store_dir = str(self.memory_store_dir(task))
        # The store is a slice of the runtime, so like the export it travels
        # as a runtime read root (and the write excuse covers its writes).
        runtime_roots = [str(Path(export).resolve()), store_dir, *plan["node_roots"]]
        if plan["pi_read_root"]:
            runtime_roots.append(plan["pi_read_root"])
        runtime_roots.extend(plan["addon_roots"])
        if plan["bundle"]:
            runtime_roots.append(plan["bundle"])
        runtime_roots.extend(tls_read_roots())
        services = [{"kind": "unix", "path": str(socket_path)},
                    {"kind": "tcp", "port": MAINTENANCE_ZAI_PORT},
                    {"kind": "unix", "path": MDNS_RESPONDER}]
        # The manifest's project_id names the store directory, so it carries
        # the storage-safe component (the claude-mem project name may hold a
        # "/"; MANIFEST_ID_RE and the Seatbelt literals it feeds must not).
        return {"version": 1, "task_id": task["task_id"],
                "project_id": self._storage_project(task["project_id"]),
                "component": "pi",
                "read_roots": sorted({attempt, store_dir}),
                "write_roots": sorted({attempt, store_dir}),
                "runtime_read_roots": sorted(set(runtime_roots)),
                "services": services}

    def _profile_text(self, manifest, library_paths=()):
        return sandbox.maintenance_profile(manifest, library_paths=library_paths)

    def _acquire_project_lock(self, project_id):
        """The exclusive non-blocking per-project lock; None when busy. At
        most one maintenance task runs per project, and this lock is never
        the coding writer lock."""
        path = self.project_lock_path(project_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"project": project_id, "pid": os.getpid(),
                                 "since": time.time()}).encode())
        return fd

    def _launch_validation(self, task, manifest):
        sandbox.validate_maintenance_manifest(manifest, runtime=self.runtime,
                                              protected=self.protected_paths(task),
                                              maintenance_storage=self.maintenance_storage_root,
                                              pi_release_root=self.launch_plan(task.get("worktree")).get(
                                                  "pi_release_root"))

    def note_child(self, task_id, pid, started_at=None):
        """Record the LAUNCHED subprocess's pid and start time (never the
        controller's) the moment it exists, so crash reconciliation cannot
        mistake a recycled pid for the attempt (Task 3b-2)."""
        return self._transition(task_id,
                                worker_session={"pid": int(pid),
                                                "started_at": float(started_at or time.time())})

    def record_usage(self, task_id, usage):
        """Record the token usage a finished session reported (no authority:
        it changes no state but the artifact)."""
        task = self.task(task_id)
        artifacts = dict(task["artifacts"])
        artifacts["usage"] = usage
        self._transition(task_id, artifacts=artifacts)

    def run(self, task_id, *, library_paths=()):
        """Drive one task: ``queued -> running -> done|failed|held``.

        Never acquires the coding writer lock. At most one task runs per
        project: a busy project leaves the task queued and reports
        ``project_busy``. The manifest is built, validated, recorded (digest
        and profile digest — the profile text covers ``library_paths``) and
        recomputed immediately before launch; any difference refuses the
        launch (``failed``, ``manifest_changed``). The attempt runs through
        the pluggable executor; an attempt past the deadline counts as
        transient, one automatic transient retry follows, quota exhaustion
        (``failure.kind == "exhausted"``) becomes a hold with the reset time
        and is never retried.
        """
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"Unknown maintenance task {task_id}")
        if task["state"] != QUEUED:
            return {"task_id": task_id, "state": task["state"], "status": task["state"]}
        if task["requested_outputs"] == ["graph"]:
            # Graph-only tasks never launch Pi: the controller-side helper
            # runs the refresh (Graphify's structural extractor needs no
            # model; a Pi session for one tool would spend quota for
            # nothing — manager decision, Task 7a).
            lock_fd = self._acquire_project_lock(task["project_id"])
            if lock_fd is None:
                return {"task_id": task_id, "state": QUEUED, "status": "project_busy",
                        "project_id": task["project_id"]}
            try:
                while True:
                    outcome = self._attempt_graph(task_id)
                    if outcome.get("retry"):
                        continue
                    # Task 7b: a settled refresh releases its frozen export
                    # once nothing can retry the task anymore.
                    self._release_settled_export(task_id)
                    return outcome
            finally:
                os.close(lock_fd)
        lock_fd = self._acquire_project_lock(task["project_id"])
        if lock_fd is None:
            return {"task_id": task_id, "state": QUEUED, "status": "project_busy",
                    "project_id": task["project_id"]}
        try:
            while True:
                outcome = self._attempt(task_id, library_paths)
                if outcome.get("retry"):
                    continue
                return outcome
        finally:
            os.close(lock_fd)

    def _attempt(self, task_id, library_paths):
        task = self.task(task_id)
        attempt = task["attempt"] + 1
        bridge = MaintenanceBridge(self, task_id, self._adapter_for(task))
        self._active_bridge = bridge
        try:
            try:
                bridge.open()
            except OSError as exc:
                record = self._transition(task_id, state=FAILED, attempt=attempt,
                                          error={"kind": "bridge_socket",
                                                 "detail": short(exc)})
                return {"task_id": task_id, "state": FAILED, "status": FAILED,
                        "error": record["error"]}
            try:
                manifest = self.build_manifest(task)
                try:
                    self._launch_validation(task, manifest)
                except sandbox.ProtectedRootError as exc:
                    # A dependency needs a protected root (s5-pi-managed-
                    # install scope 3): a setup fact the controller names and
                    # holds on — never a launch failure.
                    detail = short(exc)
                    record = self._transition(task_id, state=HELD, attempt=attempt,
                                              error={"kind": "needs_setup",
                                                     "missing": f"a dependency needs a "
                                                                f"protected root: {detail}"})
                    return {"task_id": task_id, "state": HELD, "status": HELD,
                            "error": record["error"]}
                except BoundaryError as exc:
                    record = self._transition(task_id, state=FAILED, attempt=attempt,
                                              error={"kind": "manifest_invalid",
                                                     "detail": short(exc)})
                    return {"task_id": task_id, "state": FAILED, "status": FAILED,
                            "error": record["error"]}
                access_hash = sandbox.manifest_digest(manifest)
                profile_digest = sha256_text(self._profile_text(manifest, library_paths))
                started = time.monotonic()
                notes_sync = self._notes_sync(task)
                self._transition(task_id, state=RUNNING, attempt=attempt,
                                 worker_session={"pid": os.getpid(),
                                                 "started_at": time.time()},
                                 access_manifest_hash=access_hash,
                                 profile_digest=profile_digest,
                                 notes_sync=notes_sync)
                # Immediately before launch: recompute both digests from the
                # task as stored and refuse on any difference.
                fresh = self.task(task_id)
                if sandbox.manifest_digest(self.build_manifest(fresh)) != access_hash \
                        or sha256_text(self._profile_text(self.build_manifest(fresh),
                                                          library_paths)) != profile_digest:
                    record = self._transition(task_id, state=FAILED,
                                              error={"kind": "manifest_changed"})
                    return {"task_id": task_id, "state": FAILED, "status": FAILED,
                            "error": record["error"]}
                try:
                    outcome = self.executor(fresh, manifest, bridge) or {}
                except Exception as exc:  # a crashed launch is transient
                    outcome = {"status": "failed",
                               "failure": {"kind": "executor_error",
                                           "message": short(exc)}}
                elapsed = time.monotonic() - started
            finally:
                bridge.close()
                self._active_bridge = None
        except OSError as exc:
            record = self._transition(task_id, state=FAILED,
                                      error={"kind": "launch", "detail": short(exc)})
            return {"task_id": task_id, "state": FAILED, "status": FAILED,
                    "error": record["error"]}
        return self._settle(task_id, outcome, attempt, elapsed)

    def _notes_sync(self, task):
        """The notes_sync a running attempt records (Task 3c): claude-mem
        captures the memory itself — ``managed_by_claude_mem`` while its
        worker answers health (search works), ``unavailable`` when it does
        not; an adapter that writes still confirms its own revision through
        notes_confirmed, so its value stays untouched here."""
        adapter = self._adapter_for(task)
        if getattr(adapter, "name", None) == "claude-mem":
            healthy = adapter.health()["status"] == "ok"
            return "managed_by_claude_mem" if healthy else "unavailable"
        if not getattr(adapter, "available", True):
            return "unavailable"
        return task.get("notes_sync")

    def _settle(self, task_id, outcome, attempt, elapsed):
        """Apply the executor's outcome (or the deadline's verdict) to the
        task. Returns the run result, or ``{"retry": True}`` for the one
        automatic transient retry."""
        status = outcome.get("status")
        failure = outcome.get("failure") if isinstance(outcome.get("failure"), dict) else None
        past_deadline = elapsed >= self.deadline_seconds
        if status == "done" and not past_deadline:
            record = self._transition(task_id, state=DONE,
                                      worker_session=outcome.get("worker_session")
                                      if isinstance(outcome.get("worker_session"), str)
                                      else None)
            return {"task_id": task_id, "state": DONE, "status": DONE,
                    "attempt": record["attempt"]}
        if status == "held" or (failure is not None and failure.get("kind") == "exhausted"):
            error = outcome.get("error") if isinstance(outcome.get("error"), dict) else None
            if failure is not None and failure.get("kind") == "exhausted":
                # Quota exhaustion is a hold with the reset time, never a
                # retry or a model switch.
                error = {"kind": "exhausted", "reset_at": failure.get("reset_at")}
            elif error is None:
                error = {"kind": "held"}
            record = self._transition(task_id, state=HELD, error=error)
            return {"task_id": task_id, "state": HELD, "status": HELD,
                    "attempt": record["attempt"], "error": record["error"]}
        transient = failure is not None and failure.get("kind") == "transient"
        if (transient or past_deadline or status not in ("done", "failed")) and \
                attempt <= self.transient_retries:
            # One automatic transient retry; the attempt that outran the
            # deadline counts as transient whatever it reported.
            kind = "deadline" if past_deadline and not transient else \
                ("transient" if transient else "executor_error")
            self._transition(task_id, state=QUEUED, attempt=attempt,
                             error={"kind": kind, "attempts": attempt},
                             worker_session=None, reason="transient_retry")
            return {"retry": True}
        error = outcome.get("error") if isinstance(outcome.get("error"), dict) else None
        if error is None:
            kind = "deadline" if past_deadline else \
                ("transient" if transient else
                 "executor_error" if status not in ("done", "failed") else "failed")
            error = {"kind": kind, "attempts": attempt}
            if failure is not None and failure.get("kind") not in (None, "transient"):
                error = {"kind": failure.get("kind"), "attempts": attempt}
        record = self._transition(task_id, state=FAILED, error=error, worker_session=None)
        return {"task_id": task_id, "state": FAILED, "status": FAILED,
                "attempt": record["attempt"], "error": record["error"]}

    # -- accepted-stage refresh execution (Task 7a) ------------------------

    def _graph_store_for(self, task):
        """The store this task's refresh builds through: the injected factory
        (tests, controller-configured stores) or the production store with
        the helper-sandbox command wrapper."""
        if self.graph_store_factory is not None:
            return self.graph_store_factory(task)
        from . import graph_bridge
        from .plugins import resolve_plugins
        project = task.get("worktree")
        settings = parse_graphify(resolve_plugins(self.cfg, project)["graphify"])
        backend = graph_bridge.ensure(self.cfg, project)
        if backend is None:
            raise ValueError("graphify is disabled (plugins.graphify.enabled)")
        return GraphStore(self.runtime, settings,
                          command_wrapper=self._graph_command_wrapper(task))

    def _graph_command_wrapper(self, task):
        """The sandbox command wrapper for one task's Graphify builds.

        Every real extraction runs under ``sandbox.maintenance_command`` with
        a ``component: "helper"`` manifest — read: the task's export plus the
        interpreter's measured runtime roots; write: that build's staging,
        temp and cache directories only; services: none. The read-isolation
        preflight runs first inside ``maintenance_command``; a host that
        cannot enforce the profile raises BoundaryError, which the refresh
        records as ``held`` with ``needs_setup`` — never an unsandboxed
        fallback."""
        task_id = task["task_id"]

        def wrap(command, source, out_dir):
            export = self._stage_export_path(task)
            if export is None:
                raise BoundaryError("the task carries no stage export; refusing "
                                    "to build outside the helper sandbox")
            return helper_launch(task_id=task_id,
                                 project_id=self._storage_project(task["project_id"]),
                                 worktree=task["worktree"],
                                 export_path=export,
                                 runtime=self.runtime,
                                 command=command, source=Path(source),
                                 out_dir=Path(out_dir),
                                 protected=self.protected_paths(task))

        return wrap

    def _stage_export_path(self, task):
        export = ((task.get("artifacts") or {}).get("export") or {}).get("path")
        return Path(export) if export else None

    def _attempt_graph(self, task_id):
        """One controller-side refresh attempt, settled exactly like a Pi
        attempt (deadline, transient retry, held needs_setup)."""
        task = self.task(task_id)
        attempt = task["attempt"] + 1
        started = time.monotonic()
        self._transition(task_id, state=RUNNING, attempt=attempt,
                         worker_session={"pid": os.getpid(),
                                         "started_at": time.time()})
        try:
            outcome = self._graph_refresh_outcome(task_id)
        except Exception as exc:  # a crashed refresh is a transient attempt
            outcome = {"status": "failed",
                       "failure": {"kind": "executor_error", "message": short(str(exc))}}
        elapsed = time.monotonic() - started
        return self._settle(task_id, outcome, attempt, elapsed)

    def _graph_refresh_outcome(self, task_id):
        """Run the refresh and settle-ready outcome for one task."""
        task = self.task(task_id)
        record = ((task.get("artifacts") or {}).get("export") or {}).get("record")
        if not isinstance(record, dict):
            return {"status": "failed",
                    "error": {"kind": "invalid_export",
                              "detail": "the task carries no stage export record"}}
        store = self._graph_store_for(task)
        try:
            result = store.prepare_export(record)
        except BoundaryError as exc:
            # The helper sandbox itself could not be built or enforced:
            # a setup fact, held — never a failed build, never a fallback.
            result = {"status": "held", "reason": str(exc)}
        stage_binding = self._publish_stage_binding(task, result, store)
        self._record_graph_refresh(task_id, self._refresh_result(result),
                                   stage_binding=stage_binding)
        if result.get("status") == "ready":
            return {"status": "done"}
        if result.get("status") == "held":
            return {"status": "held",
                    "error": {"kind": "needs_setup",
                              "missing": short(str(result.get("reason") or "held"))}}
        error = {"kind": short(str(result.get("status") or "failed"))}
        if result.get("reason"):
            error["detail"] = short(str(result["reason"]))
        return {"status": "failed", "error": error}

    @staticmethod
    def _refresh_result(result):
        """A non-ready prepare_export result never carries a graph id past
        this point: the diagnostic id of a failed build is dropped here, so
        the recorded refresh can never be mistaken for a current graph."""
        if isinstance(result, dict) and result.get("status") != "ready":
            return {key: value for key, value in result.items() if key != "graph_id"}
        return result

    def _publish_stage_binding(self, task, result, graphs):
        """Publish one ready refresh's stage binding (Task 7b): the
        working-tree binding document of the accepted snapshot's graph plus
        the per-task stage binding record — repository, worktree, scope,
        accepted snapshot/tree, graph id, created_at — under
        ``<runtime>/graphs/stage-bindings/``. Only a stage task (an
        accepted-stage refresh) publishes; other graph tasks keep their
        record alone."""
        if (task.get("artifacts") or {}).get("stage") is None \
                or result.get("status") != "ready":
            return None
        binding_path = graphs.write_binding(result, context="working_tree")
        binding = result.get("binding") or {}
        record = {"schema": STAGE_BINDING_SCHEMA,
                  "task_id": task["task_id"],
                  "stage_id": (task["artifacts"].get("stage") or {}).get("stage_id"),
                  "repository": {"id": task.get("repository_id")},
                  "worktree": {"root": task.get("worktree")},
                  "scope": (binding.get("scope") or {}).get("relative"),
                  "snapshot": binding.get("snapshot"),
                  "tree": binding.get("tree"),
                  "graph_id": result.get("graph_id"),
                  "artifact": result.get("artifact"),
                  "binding": str(binding_path),
                  "created_at": time.time()}
        write_stage_binding(self.runtime, record)
        return record

    def _record_graph_refresh(self, task_id, result, *, stage_binding=None):
        """Record one refresh result as the task's graph artifact (built from
        a prepare_export result; see ``_write_refresh_record`` for the
        invariant). ``stage_binding`` (Task 7b) names the published stage
        binding's binding document, so a ready record carries where its
        distributable binding lives."""
        status = result.get("status") if isinstance(result, dict) else None
        if status == "ready":
            state = "reused" if result.get("reused") else "ready"
            binding = result.get("binding") or {}
            record = {"state": state,
                      "graph_id": result.get("graph_id"),
                      "reused": bool(result.get("reused")),
                      "artifact": result.get("artifact"),
                      "snapshot": binding.get("snapshot"),
                      "tree": binding.get("tree"),
                      "scope": (binding.get("scope") or {}).get("relative"),
                      "refreshed_at": time.time()}
            if stage_binding is not None:
                record["binding"] = stage_binding.get("binding")
                record["stage_binding"] = str(
                    graph.stage_bindings_dir(self.runtime)
                    / f"{task_id}.json")
        else:
            if isinstance(result, dict) and result.get("graph_id") is not None:
                raise ValueError("only a ready refresh may be marked current; "
                                 f"a {status!r} refresh never carries a graph id")
            record = {"state": "held" if status == "held" else "failed",
                      "reason": short(str((result or {}).get("reason") or status or "failed")),
                      "refreshed_at": time.time()}
        return self._write_refresh_record(task_id, record)

    def _write_refresh_record(self, task_id, record):
        """Write one settled refresh record as the task's graph artifact.

        Only a ready/reused record ever carries a graph id: a failed, held or
        timed-out refresh can never be marked current, and a record that
        tries raises — the guarantee is structural, not conventional."""
        state = record.get("state")
        if state not in ("ready", "reused") and record.get("graph_id") is not None:
            raise ValueError("only a ready refresh may be marked current; "
                             f"a {state!r} refresh never carries a graph id")
        task = self.task(task_id)
        artifacts = dict(task["artifacts"])
        artifacts["graph"] = record
        self._transition(task_id, artifacts=artifacts)
        return record

    def refresh_graph(self, task_id):
        """Run the controller-side refresh for one task WITHOUT driving the
        task state machine (the ``graph.refresh`` bridge op and re-checks):
        rebuild-or-reuse from the task's own immutable export record and
        record the result. A settled ready refresh whose export was already
        released (Task 7b releases it once nothing can retry the task)
        re-checks its published artifact instead — the export was only the
        build's input; a valid artifact IS the reuse."""
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"Unknown maintenance task {task_id}")
        if "graph" not in (task.get("requested_outputs") or []):
            raise ValueError("the task holds no graph output")
        if self.graph_store_factory is None:
            from . import graph_bridge
            backend = graph_bridge.ensure(self.cfg, task.get("worktree"))
            if backend is None:
                raise ValueError("graphify is disabled (plugins.graphify.enabled)")
        record = ((task.get("artifacts") or {}).get("export") or {}).get("record")
        if not isinstance(record, dict):
            raise ValueError("the task carries no stage export record")
        settled = (task.get("artifacts") or {}).get("graph")
        export = Path(record["export_path"])
        if isinstance(settled, dict) and settled.get("state") in ("ready", "reused") \
                and settled.get("artifact") and not export.exists():
            if not check_artifact(settled["artifact"]):
                return self._write_refresh_record(
                    task_id, {**settled, "reused": True, "refreshed_at": time.time()})
        store = self._graph_store_for(task)
        try:
            result = store.prepare_export(record)
        except BoundaryError as exc:
            result = {"status": "held", "reason": str(exc)}
        stage_binding = self._publish_stage_binding(task, result, store)
        return self._record_graph_refresh(task_id, self._refresh_result(result),
                                          stage_binding=stage_binding)

    def graph_refresh_record(self, task_id):
        """The task's recorded refresh state (or None): ready/reused carry a
        graph id; failed/held never do."""
        task = self.task(task_id)
        if task is None:
            return None
        return (task.get("artifacts") or {}).get("graph")

    def _task_export_retryable(self, task):
        """Whether a settled graph task can still be retried: the queue's
        view of the one shared predicate :func:`task_export_retryable`, under
        this queue's transient budget."""
        return task_export_retryable(task, self.transient_retries)

    def _release_settled_export(self, task_id):
        """Remove a settled graph task's frozen stage export once its refresh
        record settled and the task can no longer be retried (Task 7b).

        The published artifact (done) or the recorded failure already carry
        everything the refresh produced; the export was only the build's
        immutable input. A retryable task keeps its export; a removal that
        fails is left for `graph prune`'s export sweep (the backstop), never
        for the settle path to retry."""
        task = self.task(task_id)
        if task is None or task["requested_outputs"] != ["graph"]:
            return
        if task["state"] not in (DONE, FAILED, HELD):
            return
        if not isinstance((task["artifacts"] or {}).get("graph"), dict):
            return  # the refresh record never settled: nothing to release from
        if self._task_export_retryable(task):
            return
        export = self._stage_export_path(task)
        if export is None or not export.exists():
            return
        try:
            remove_frozen_tree(export)
        except OSError:
            return  # the prune sweep is the backstop
        artifacts = dict(task["artifacts"])
        artifacts["export"] = {**artifacts["export"], "released": True}
        self._transition(task_id, artifacts=artifacts, reason="stage_export_released")

    def reconcile_crashes(self):
        """Reconcile tasks left running by a dead controller: `queued` again
        when attempts remain, else `failed`, each with an event. A live owner
        (pid recorded like the existing calls) is left alone."""
        for task in self.tasks():
            if task["state"] != RUNNING:
                continue
            owner = task["worker_session"] if isinstance(task["worker_session"], dict) else {}
            pid = owner.get("pid")
            if owner_alive(pid, task["task_id"], owner.get("started_at")):
                continue
            if task["attempt"] <= self.transient_retries:
                self._transition(task["task_id"], state=QUEUED, worker_session=None,
                                 reason="reconciled")
            else:
                self._transition(task["task_id"], state=FAILED,
                                 error={"kind": "crashed", "pid": pid},
                                 worker_session=None, reason="reconciled")

    # -- bridge support -------------------------------------------------

    def export_dir(self, task):
        path = (task.get("artifacts") or {}).get("export", {}).get("path")
        return Path(path) if path else None

    def claim_mutation(self, task_id, mutation_id):
        """At-most-once guard for a mutating bridge op: True when this
        mutation_id was fresh for the task, False for a repeat. The claim
        also appends to the task log, so it mirrors into the JSONL recovery
        mirror and rebuild replays it (3b-1 review carry-over (b))."""
        with self.store.db:
            try:
                self.store.db.execute("INSERT INTO maintenance_mutations VALUES (?,?,?)",
                                      (task_id, mutation_id, time.time()))
            except sqlite3.IntegrityError:
                return False
            self.store.db.execute(
                "INSERT INTO maintenance_task_log(task_id, record) VALUES (?,?)",
                (task_id, json.dumps({"task_id": task_id, "mutation_id": mutation_id},
                                     sort_keys=True)))
        self.contexts.export()
        return True

    def notes_confirmed(self, task_id, revision):
        """Mark the task's notes synced — only an adapter-confirmed revision
        ever does (the unavailable adapter never will)."""
        task = self.task(task_id)
        artifacts = dict(task["artifacts"])
        artifacts["notes"] = {"revision": revision, "synced_at": time.time()}
        self._transition(task_id, artifacts=artifacts, notes_sync="synced")

    def store_report(self, task_id, summary):
        """Store a bounded ``task.report`` summary as a task artifact. It has
        no effect on authority: nothing about the report changes state."""
        task = self.task(task_id)
        truncated = len(summary.encode("utf-8")) > MAX_REPORT_BYTES
        data = summary.encode("utf-8")[:MAX_REPORT_BYTES]
        directory = self.attempt_root / task_id
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "task-report.md"
        temporary = directory / "task-report.tmp"
        temporary.write_bytes(data)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        artifacts = dict(task["artifacts"])
        artifacts["task_report"] = {"path": str(path),
                                    "sha256": hashlib.sha256(data).hexdigest(),
                                    "size": len(data), "truncated": truncated}
        self._transition(task_id, artifacts=artifacts)


class MaintenanceBridge:
    """The task-local unix-socket server the controller runs for one attempt.

    One JSON object per line, requests and responses bounded at 64 KiB. Every
    request authenticates with the attempt token (compared with
    ``hmac.compare_digest``; never logged, never stored, never returned) and
    the bound task id; anything else is denied and recorded. Export reads are
    component-aware ``O_NOFOLLOW`` opens inside the task's export directory
    — traversal, absolute paths, planted symlinks and swapped components are
    refused at the open itself. Notes ops carry the project bound from the
    task, never from the request. Mutating ops need a per-task-unique
    ``mutation_id``.
    """

    #: The ops this bridge serves; mutating ones require a mutation_id.
    #: ``graph.refresh`` is deliberately NOT mutating: it takes no
    #: caller-supplied content (the export is bound to the task), and its
    #: effect is idempotent — a content-addressed build-or-reuse under the
    #: artifact lock plus a deterministic refresh record — so a repeated
    #: call converges to the same state and there is nothing unbounded to
    #: guard with an at-most-once claim (notes.write/task.report append
    #: distinct caller content, which is why they carry a mutation_id).
    #: Task 7b: ``graph.refresh`` runs the build OFF the serving thread (the
    #: bridge serves every op from one thread, and a whole Graphify build
    #: would starve every other op for minutes). The op answers
    #: ``{"status": "pending"}`` naming the ``graph.refresh_status`` follow-up;
    #: that read-only op reports ``idle``/``pending``/the completed result.
    #: The worker thread owns its thread-bound Store, runs one
    #: ``refresh_graph`` (one build-or-reuse, bounded by the graphify build
    #: timeout the adapter enforces) and publishes the recorded result;
    #: ``close`` joins it bounded by the queue's maintenance deadline.
    OPS = ("export.list", "export.read", "notes.search", "notes.read", "notes.write",
           "task.report", "graph.refresh", "graph.refresh_status")
    MUTATING_OPS = ("notes.write", "task.report")

    def __init__(self, queue, task_id, adapter, base_dir=None):
        self.queue = queue
        self.task_id = task_id
        self.adapter = adapter
        # The queue's base (tests and Task 3b-2 inject a task-owned one)
        # unless the caller overrides it for this bridge.
        self.base_dir = base_dir if base_dir is not None \
            else getattr(queue, "bridge_dir", BRIDGE_SOCKET_DIR)
        self.token = secrets.token_hex(32)
        self.dir = None
        self.path = None
        self._server = None
        self._thread = None
        self._serving = False
        self._serving_store = None
        self._serving_queue = None
        self._serving_lock = threading.Lock()
        # Task 7b: the one background graph refresh this bridge may run.
        self._refresh_lock = threading.Lock()
        self._refresh_thread = None
        self._refresh_result = None

    # -- lifecycle ------------------------------------------------------

    def open(self):
        """Bind the socket in a fresh 0700 task-owned directory."""
        base = Path(self.base_dir)
        base.mkdir(parents=True, exist_ok=True)
        # realpath: a base under a symlink (/var -> /private/var on macOS)
        # would give a socket path the manifest validator rightly rejects.
        self.dir = Path(os.path.realpath(tempfile.mkdtemp(dir=str(base), prefix=BRIDGE_SOCKET_PREFIX)))
        os.chmod(self.dir, 0o700)
        self.path = self.dir / "bridge.sock"
        # sun_path must stay under the 104-byte limit: a longer path could
        # never be bound or dialed.
        assert len(str(self.path).encode("utf-8")) < UNIX_SOCKET_PATH_LIMIT, \
            f"bridge socket path exceeds sun_path: {self.path}"
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(self.path))
        self._server.listen(8)
        self._serving = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self

    def close(self):
        """Stop serving and remove the socket directory. The serving store is
        closed by the serving thread itself as it exits (a sqlite3 connection
        may only be used, closed included, by its creating thread). Every
        swap and read of ``_server``/``_thread``/``_serving_store`` happens
        under ``_serving_lock`` (3b-1 review carry-over (c)): close() and the
        accept loop's exit can never both act on the same store, and the
        joins happen OUTSIDE the lock so a thread exiting through it cannot
        deadlock against the closer."""
        self._serving = False
        with self._refresh_lock:
            refresh_thread = self._refresh_thread
        if refresh_thread is not None and refresh_thread.is_alive() \
                and refresh_thread is not threading.current_thread():
            # Bounded by the existing maintenance deadline: a build that
            # outruns it is left to finish in its daemon thread, and its
            # transactional record lands whenever it does (idempotent).
            refresh_thread.join(timeout=max(1.0, self.queue.deadline_seconds))
        with self._serving_lock:
            server, self._server = self._server, None
        if server is not None:
            try:
                server.close()  # unblocks the accept loop
            except OSError:
                pass
        with self._serving_lock:
            thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10)
        with self._serving_lock:
            store, self._serving_store, self._serving_queue = self._serving_store, None, None
        if store is not None:  # the thread never exited: best effort only
            try:
                store.db.close()
            except sqlite3.Error:
                pass
        if self.dir is not None:
            shutil.rmtree(self.dir, ignore_errors=True)
        self.dir = self.path = None

    def _queue_for_serving(self):
        """The queue the SERVING thread uses. sqlite3 connections are
        thread-bound, so the accept thread never touches the controller's
        connection; it gets its own Store over the same database (WAL: the
        two writers serialize on SQLite's locks, and the JSONL mirror on its
        flock), created once under the lock so close() always pairs with it.
        Deferred import: store imports this module at module level."""
        with self._serving_lock:
            if self._serving_queue is None:
                from .store import Store
                self._serving_store = Store(self.queue.store.root)
                self._serving_queue = MaintenanceQueue(
                    self.queue.cfg, self._serving_store, executor=self.queue.executor,
                    adapter=self.adapter, bridge_dir=self.queue.bridge_dir,
                    graph_store_factory=self.queue.graph_store_factory,
                    reconcile=False)
        return self._serving_queue

    def _accept_loop(self):
        # The serving store is created exactly once, here at loop start, and
        # closed here as the loop exits — a sqlite3 connection may only be
        # used by its creating thread, close() included. The server socket is
        # captured under _serving_lock: close() may null the attribute any
        # moment (carry-over (c)).
        self._queue_for_serving()
        with self._serving_lock:
            server = self._server
        try:
            while self._serving:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                try:
                    connection.settimeout(30)
                    self._serve(connection)
                except OSError:
                    pass
                finally:
                    try:
                        connection.close()
                    except OSError:
                        pass
        finally:
            with self._serving_lock:
                store, self._serving_store, self._serving_queue = self._serving_store, None, None
            if store is not None:
                try:
                    store.db.close()
                except sqlite3.Error:
                    pass

    def _serve(self, connection):
        stream = connection.makefile("rb")
        try:
            while True:
                line = stream.readline(MAX_REQUEST_BYTES + 1)
                if not line:
                    return
                oversized = len(line.rstrip(b"\r\n")) > MAX_REQUEST_BYTES
                response = ({"status": "bad_request",
                             "reason": "request exceeds 64 KiB"} if oversized
                            else self.handle_line(line))
                connection.sendall(self._encode(response) + b"\n")
                if oversized:
                    return  # the rest of the line is not another request
        finally:
            stream.close()

    @staticmethod
    def _encode(response):
        data = json.dumps(response)
        return data.encode("utf-8")

    # -- protocol -------------------------------------------------------

    def handle_line(self, line):
        """One request line as the response dict (pure; testable directly)."""
        try:
            request = json.loads(line.decode("utf-8", errors="strict"))
        except (ValueError, UnicodeDecodeError):
            return {"status": "bad_request", "reason": "request is not one JSON object"}
        if not isinstance(request, dict):
            return {"status": "bad_request", "reason": "request is not one JSON object"}
        return self.handle(request)

    def handle(self, request):
        """One decoded request as the response dict."""
        if not self._serving:
            return {"status": "denied"}
        queue = self._queue_for_serving()
        token, task_id = request.get("token"), request.get("task_id")
        authenticated = isinstance(token, str) and hmac.compare_digest(token, self.token) \
            and task_id == self.task_id
        if not authenticated:
            try:
                queue.contexts.append_event(self._task()["session_id"], {
                    "kind": "maintenance_bridge_denied",
                    "payload": {"task_id": self.task_id,
                                "op": short(request.get("op"), 80)}})
            except (ValueError, sqlite3.Error, OSError):
                pass  # the denial is answered even when it cannot be recorded
            return {"status": "denied"}
        op = request.get("op")
        if not isinstance(op, str) or op not in self.OPS:
            return {"status": "unknown_op"}
        args = request.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {"status": "bad_request", "reason": "args must be an object"}
        if "project" in args:
            # The project is bound from the task, never from the request.
            return {"status": "bad_request", "reason": "project is bound to the task"}
        handler = getattr(self, "_op_" + op.replace(".", "_"))
        if op in self.MUTATING_OPS:
            mutation_id = request.get("mutation_id")
            if not isinstance(mutation_id, str) or not mutation_id.strip():
                return {"status": "bad_request", "reason": f"{op} needs a mutation_id"}
            # The arguments are validated BEFORE the mutation id is claimed,
            # so a malformed request can never burn the id (carry-over (d)).
            refusal = self._mutation_refusal(op, args)
            if refusal is not None:
                return refusal
            if not queue.claim_mutation(self.task_id, mutation_id):
                return {"status": "duplicate_mutation"}
        try:
            return self._bound(handler(args))
        except (ValueError, LookupError) as exc:
            return {"status": "refused", "reason": short(exc)}
        except (sqlite3.Error, OSError) as exc:
            # An op never kills the serving thread; the failure is answered.
            return {"status": "error", "reason": short(exc)}

    def _task(self):
        task = self._queue_for_serving().task(self.task_id)
        if task is None:
            raise ValueError(f"Unknown maintenance task {self.task_id}")
        return task

    @staticmethod
    def _mutation_refusal(op, args):
        """The bad_request refusal for a mutating op's arguments, or None
        when they pass the op's own validation (shared with the handler, so
        the pre-claim check and the handler can never drift apart)."""
        if op == "notes.write":
            note = args.get("note")
            if not isinstance(note, dict) or not note:
                return {"status": "bad_request", "reason": "note must be an object"}
            expected = args.get("expected_revision")
            if expected is not None and not isinstance(expected, (str, int)):
                return {"status": "bad_request", "reason": "expected_revision must be a string, "
                                                           "an integer or null"}
            return None
        if op == "task.report":
            summary = args.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                return {"status": "bad_request", "reason": "summary must be a non-empty string"}
            return None
        return None

    def _bound(self, response):
        """The response capped at the protocol bound, truncating content."""
        if len(self._encode(response)) <= MAX_RESPONSE_BYTES:
            return response
        trimmed = dict(response)
        if isinstance(trimmed.get("content"), str):
            trimmed["content"] = trimmed["content"][:MAX_RESPONSE_BYTES - 1024]
            trimmed["truncated"] = True
            if len(self._encode(trimmed)) <= MAX_RESPONSE_BYTES:
                return trimmed
        return {"status": response.get("status"), "truncated": True,
                "reason": "response exceeded 64 KiB"}

    # -- ops ------------------------------------------------------------

    def _export_dir(self):
        export = self._queue_for_serving().export_dir(self._task())
        if export is None:
            raise LookupError("the task has no export")
        return export

    def _op_export_list(self, args):
        try:
            export = self._export_dir()
        except LookupError as exc:
            return {"status": "refused", "reason": str(exc)}
        files = []
        try:
            for entry in sorted(os.scandir(export), key=lambda item: item.name):
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files.append({"path": entry.name, "size": info.st_size})
        except OSError:
            return {"status": "refused", "reason": "the export is unreadable"}
        return {"status": "ok", "files": files}

    @staticmethod
    def _relative_parts(path):
        """The components of a relative path inside the export: no absolute
        path, no empty or '.'/'..' component (the open walk below refuses
        symlinks; this refuses the traversal spellings outright)."""
        if not isinstance(path, str) or not path.strip() or path.startswith("/"):
            return None
        parts = [part for part in path.split("/")]
        if any(part in ("", ".", "..") for part in parts):
            return None
        return parts

    def _open_in_export(self, parts):
        """Open a relative path inside the export with component-aware
        ``O_NOFOLLOW`` opens, so a symlink or a swapped component is refused
        at the boundary itself. Returns an fd, or raises OSError/ELOOP."""
        fd = os.open(self._export_dir(), os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                nxt = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = nxt
            return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError:
            os.close(fd)
            raise

    def _op_export_read(self, args):
        parts = self._relative_parts(args.get("path"))
        if parts is None:
            return {"status": "refused", "reason": "path must be relative to the export"}
        offset = args.get("offset", 0)
        limit = args.get("limit", MAX_RESPONSE_BYTES - 1024)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 \
                or isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return {"status": "bad_request", "reason": "offset and limit must be non-negative "
                                                       "and positive whole bytes"}
        try:
            fd = self._open_in_export(parts)
        except OSError as exc:
            return {"status": "refused", "reason": f"cannot open inside the export: {exc.errno}"}
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            wanted = min(limit, MAX_RESPONSE_BYTES - 1024)
            data = os.read(fd, wanted)
            truncated = len(data) == wanted and bool(os.read(fd, 1))
        except OSError as exc:
            return {"status": "refused", "reason": f"cannot read inside the export: {exc.errno}"}
        finally:
            os.close(fd)
        return {"status": "ok", "path": "/".join(parts), "offset": offset,
                "bytes": len(data),
                "content": data.decode("utf-8", errors="replace"),
                "truncated": truncated}

    def _note_args(self, args):
        """Validated non-project note arguments."""
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 512:
            return None, {"status": "bad_request", "reason": "query must be 1-512 characters"}
        limit = args.get("limit", 10)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            return None, {"status": "bad_request", "reason": "limit must be 1-100"}
        return (query, limit), None

    def _op_notes_search(self, args):
        checked, refusal = self._note_args(args)
        if refusal:
            return refusal
        query, limit = checked
        task = self._task()
        return self.adapter.search(task["project_id"], query, limit)

    def _op_notes_read(self, args):
        note_id = args.get("note_id")
        if not isinstance(note_id, str) or not note_id.strip() or len(note_id) > 256:
            return {"status": "bad_request", "reason": "note_id must be 1-256 characters"}
        task = self._task()
        return self.adapter.read(task["project_id"], note_id)

    def _op_notes_write(self, args):
        refusal = self._mutation_refusal("notes.write", args)
        if refusal is not None:
            return refusal
        note, expected = args["note"], args.get("expected_revision")
        task = self._task()
        response = self.adapter.write(task["project_id"], note, expected)
        if isinstance(response, dict) and response.get("status") == "ok" \
                and response.get("revision") is not None:
            # Only the adapter's confirmed revision marks the notes updated.
            self._queue_for_serving().notes_confirmed(self.task_id, response["revision"])
        return response

    def _op_task_report(self, args):
        refusal = self._mutation_refusal("task.report", args)
        if refusal is not None:
            return refusal
        self._queue_for_serving().store_report(self.task_id, args["summary"])
        return {"status": "ok"}

    def _op_graph_refresh(self, args):
        """``graph.refresh`` (Task 7a, off-thread since Task 7b): run the
        controller-side refresh of THIS task's bound export — no path
        argument is ever accepted (the worker cannot choose another source).
        The build runs on this bridge's one background worker (never the
        serving thread), so the op answers ``{"status": "pending"}`` naming
        the ``graph.refresh_status`` follow-up; once a refresh has completed,
        a repeat answers its recorded result. No mutation_id: the op carries
        no caller-supplied content and is idempotent (a content-addressed
        build-or-reuse plus a deterministic record), so a repeated call needs
        no at-most-once guard — see OPS."""
        if any(key in args for key in ("path", "export_path", "export", "record")):
            return {"status": "bad_request",
                    "reason": "the export is bound to the task; no path argument exists"}
        task = self._task()
        if "graph" not in (task.get("requested_outputs") or []):
            return {"status": "refused", "reason": "the task holds no graph output"}
        with self._refresh_lock:
            finished = self._refresh_result
        if finished is not None:
            return dict(finished)
        self._start_refresh_thread()
        return {"status": "pending", "task_id": self.task_id,
                "follow_up": "graph.refresh_status"}

    def _op_graph_refresh_status(self, args):
        """``graph.refresh_status`` (Task 7b): the read-only follow-up to a
        pending ``graph.refresh`` — ``idle`` (nothing asked), ``pending``
        (the worker is still building) or the completed result."""
        with self._refresh_lock:
            finished, thread = self._refresh_result, self._refresh_thread
        if finished is not None:
            return dict(finished)
        if thread is None:
            return {"status": "idle"}
        return {"status": "pending"}

    def _start_refresh_thread(self):
        """Start the one background refresh worker, exactly once."""
        with self._refresh_lock:
            if self._refresh_thread is None:
                self._refresh_thread = threading.Thread(
                    target=self._refresh_worker,
                    name=f"graph-refresh-{self.task_id}", daemon=True)
                self._refresh_thread.start()
            return self._refresh_thread

    def _refresh_worker(self):
        """One background refresh: own thread-bound Store, one
        ``refresh_graph`` (build-or-reuse, bounded by the adapter's build
        timeout), the transactional record, then the published result. Never
        raises into the thread: every failure becomes the result the status
        op answers."""
        result = None
        store = None
        try:
            from .store import Store
            store = Store(self.queue.store.root)
            queue = MaintenanceQueue(
                self.queue.cfg, store, executor=self.queue.executor,
                adapter=self.adapter, bridge_dir=self.queue.bridge_dir,
                graph_store_factory=self.queue.graph_store_factory,
                reconcile=False)
            result = {"status": "ok", "refresh": queue.refresh_graph(self.task_id)}
        except (ValueError, LookupError) as exc:
            result = {"status": "refused", "reason": short(exc)}
        except Exception as exc:  # the op never kills the worker thread
            result = {"status": "error", "reason": short(exc)}
        finally:
            if store is not None:
                try:
                    store.db.close()
                except sqlite3.Error:
                    pass
        with self._refresh_lock:
            self._refresh_result = result


def maintenance_status(store):
    """The read-only `maintenance status` report: the queued tasks (id,
    state, range, outputs, attempt, manifest hash, error, notes sync) and the
    adapter availability. Creates nothing — no schema migration, no locks,
    no reconciliation."""
    tasks = []
    if _table_exists(store, "maintenance_tasks"):
        tasks = [_status_entry(_task_record(row)) for row in store.db.execute(
            "SELECT * FROM maintenance_tasks ORDER BY created_at, task_id").fetchall()]
    adapter = default_adapter()
    return {"tasks": tasks,
            "adapter": {"name": adapter.name, "available": bool(adapter.available)}}


def _status_entry(record):
    entry = {"task_id": record["task_id"], "state": record["state"],
             "source_range": record["source_range"],
             "requested_outputs": record["requested_outputs"],
             "attempt": record["attempt"],
             "access_manifest_hash": record["access_manifest_hash"],
             "error": record["error"], "notes_sync": record["notes_sync"]}
    artifacts = record.get("artifacts") or {}
    stage = (artifacts.get("stage") or {}).get("stage_id")
    if stage:
        entry["stage_id"] = stage
    graph = artifacts.get("graph")
    if isinstance(graph, dict):
        # Per-stage refresh state (Task 7a): ready/reused carry a graph id;
        # failed/held show their state without one.
        entry["graph"] = {"state": graph.get("state"),
                          **({"graph_id": graph["graph_id"]}
                             if graph.get("graph_id") else {})}
    return entry


def format_status(report):
    """The plain-text `maintenance status` output. Every task line carries
    its task id (Stage 5 Task 6b): a manager may index this output through
    Context Mode, and a single-line snippet must still name the task it came
    from."""
    lines = [f"maintenance tasks: {len(report['tasks'])}"]
    for entry in report["tasks"]:
        source = entry["source_range"]
        lines.append(f"{entry['task_id']} {entry['state']} "
                     f"events {source['from_seq']}-{source['through_seq']} "
                     f"outputs {','.join(entry['requested_outputs'])} "
                     f"attempt {entry['attempt']} notes {entry['notes_sync'] or 'unknown'}"
                     + (f" manifest {entry['access_manifest_hash'][:12]}"
                        if entry["access_manifest_hash"] else ""))
        if entry.get("stage_id") or entry.get("graph"):
            graph = entry.get("graph") or {}
            lines.append(f"  graph [{entry['task_id']}] stage {entry.get('stage_id') or '?'}: "
                         f"{graph.get('state') or 'pending'}"
                         + (f" graph {graph['graph_id']}" if graph.get("graph_id") else ""))
        if entry["error"]:
            lines.append(f"  error [{entry['task_id']}]: {json.dumps(entry['error'], sort_keys=True)}")
    adapter = report["adapter"]
    state = "available" if adapter["available"] else "unavailable"
    lines.append(f"memory adapter: {adapter['name']} ({state})")
    return "\n".join(lines)


def add_group(sub):
    """The `maintenance` group: read-only queue status (Task 3b) plus the
    Task 7a `run` command for queued graph tasks."""
    group = sub.add_parser("maintenance",
                           help="Maintenance queue status and graph refreshes")
    commands = group.add_subparsers(dest="maintenance_command", required=True,
                                    metavar="{status,run}")
    status = commands.add_parser("status", help="List maintenance tasks and the "
                                                "memory adapter availability")
    status.add_argument("--json", action="store_true",
                        help="Print the report as JSON")
    run = commands.add_parser("run", help="Run queued graph refresh tasks now "
                                           "(controller-side; bounded by the deadline)")
    run.add_argument("task", nargs="?", metavar="TASK",
                     help="One task id (default: every queued graph task)")
    run.add_argument("--json", action="store_true", help="Print the results as JSON")


def maintenance_run_command(args, cfg, store):
    """`maintenance run [TASK]`: drive queued graph-only tasks through the
    queue's existing run path (project lock, deadline, settle). Never runs
    notes tasks — those keep their Pi launch."""
    queue = MaintenanceQueue(cfg, store)
    if args.task:
        task = queue.task(args.task)
        if task is None:
            raise ValueError(f"Unknown maintenance task {args.task}")
        if task["requested_outputs"] != ["graph"]:
            raise ValueError("maintenance run drives graph refreshes only; notes tasks "
                             "keep their Pi launch")
        results = [queue.run(args.task)]
    else:
        results = [queue.run(task["task_id"]) for task in queue.tasks()
                   if task["requested_outputs"] == ["graph"]
                   and task["state"] == QUEUED]
    if getattr(args, "json", False):
        return json.dumps({"results": results}, indent=2, default=str)
    lines = [f"maintenance run: {len(results)} task(s)"]
    for result in results:
        lines.append(f"{result.get('task_id')} {result.get('state') or result.get('status')}"
                     + (f" {json.dumps(result.get('error'), sort_keys=True)}"
                        if result.get("error") else ""))
    return "\n".join(lines)


def maintenance_command(args, store, cfg=None):
    """The `maintenance` command handler; returns the text to print."""
    if getattr(args, "maintenance_command", None) == "run":
        if cfg is None:
            raise ValueError("maintenance run needs the profile configuration")
        return maintenance_run_command(args, cfg, store)
    report = maintenance_status(store)
    return json.dumps(report, indent=2) if args.json else format_status(report)
