"""Stage 5 Task 3b-1: maintenance records, durable queue, immutable exports
and the authenticated task bridge.

`agent_harness.maintenance` owns everything the controller needs around a
maintenance task except launching Pi: the version-1 task record (SQLite,
mirrored to the 2a JSONL recovery mirror and restored by
`rebuild_from_jsonl`), `MaintenanceQueue` (deduplicating enqueue with an
immutable export, the per-project lock that never touches `Folder.lock`,
deadline/transient/quota outcome handling, crash reconciliation), the
pluggable executor whose production default HOLDS the task (Task 3b-2
launches Pi), and `MaintenanceBridge` — the task-local authenticated
unix-socket server the sandboxed extension speaks (export reads with
component-aware `O_NOFOLLOW` opens, notes ops bound to the task's project,
bounded mutations).

No Pi is launched and Basic Memory is untouched: executors and adapters are
fakes. Nothing here executes `sandbox-exec`, so unlike Task 3a's suite no
test is outer-host-only; the bridge sockets live in a task-owned temporary
directory (the production default `/private/tmp` is outer-host-only inside
this worker's sandbox, so tests inject the directory the same way Task 3b-2
will inject the launch).
"""
import contextlib
import fcntl
import gc
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked (the tests.test_worker convention).
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli
from agent_harness import context
from agent_harness import providers
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.context import ContextStore
from agent_harness.folder import Folder
from agent_harness.graph import repository_identity
from agent_harness.store import Store
from test_worker import FolderTestCase, git

try:  # Task 3b-1 adds the module; keep the import failure readable at RED
    from agent_harness import maintenance
    from agent_harness import sandbox
    from agent_harness.maintenance import (MaintenanceBridge, MaintenanceQueue,
                                           UnavailableMemoryAdapter)
except ImportError as missing:  # pragma: no cover - the RED state only
    maintenance = missing

#: One bridge request/response line may never exceed this (the protocol bound).
SIXTY_FOUR_KIB = 64 * 1024


class FakeExecutor:
    """A scripted stand-in for the Task 3b-2 launch: records what it was
    handed and returns the queued result (default: success)."""

    def __init__(self, results=None, delay=0.0):
        self.results = list(results or [{"status": "done"}])
        self.delay = delay
        self.calls = []

    def __call__(self, task, manifest, bridge):
        self.calls.append({"task_id": task["task_id"], "manifest": json.loads(json.dumps(manifest)),
                           "socket_path": bridge.path, "task": json.loads(json.dumps(task))})
        if self.delay:
            time.sleep(self.delay)
        return self.results[min(len(self.calls), len(self.results)) - 1]


class NoteWritingExecutor:
    """A fake launch that does the task's note maintenance through the
    bridge, the way the real sandboxed extension will: one authenticated
    notes.write per attempt."""

    def __init__(self):
        self.calls = []

    def __call__(self, task, manifest, bridge):
        self.calls.append(task["task_id"])
        response = ask(bridge, {"token": bridge.token, "task_id": task["task_id"],
                                "op": "notes.write",
                                "args": {"note": {"id": "session/notes",
                                                  "text": f"events {task['source_range']}"},
                                         "expected_revision": None},
                                "mutation_id": f"write-{task['task_id']}"})
        assert response["status"] == "ok", response
        return {"status": "done"}


class CountingAdapter:
    """A memory adapter that records every op and confirms revisions."""

    available = True
    name = "counting"

    def __init__(self, note_text=None):
        self.searches, self.reads, self.writes = [], [], []
        self.note_text = note_text if note_text is not None else "note body"

    def search(self, project, query, limit):
        self.searches.append((project, query, limit))
        return {"status": "ok", "results": [{"id": "n1", "title": query}]}

    def read(self, project, note_id):
        self.reads.append((project, note_id))
        return {"status": "ok", "note": {"id": note_id, "text": self.note_text}}

    def write(self, project, note, expected_revision):
        self.writes.append((project, note, expected_revision))
        return {"status": "ok", "revision": f"r{len(self.writes) + 1}"}


def ask(bridge, request=None, raw=None):
    """One bridge round trip over a real unix socket."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(15)
    client.connect(str(bridge.path))
    try:
        client.sendall((raw if raw is not None else json.dumps(request)).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(SIXTY_FOUR_KIB)
            if not chunk:
                break
            data += chunk
        return json.loads(data.decode())
    finally:
        client.close()


class MaintenanceWorld(FolderTestCase):
    """A git repository, its controller runtime (Store + ContextStore) and the
    maintenance configuration every test drives."""

    def setUp(self):
        super().setUp()
        self.store = Store(self.root / "runtime")
        self.contexts = ContextStore(self.store)
        # Task 3c: claude-mem's port pinned to a closed loopback port for the
        # whole world — every default_adapter consult stays hermetic (never
        # the real worker that may run on the host). The gated live tests
        # never inherit this (they live in tests/test_claude_mem.py).
        from tests.test_claude_mem import pin_closed_port
        pin_closed_port(self)
        self.scratch = self.root / "scratch"
        # Short, task-owned socket base: /private/tmp (the production default)
        # is unwritable inside this sandbox, so tests inject their own the way
        # Task 3b-2 injects the launch — shallow, because sun_path must stay
        # under 104 bytes and this suite's TMPDIR is already deep.
        self._bridge_world = tempfile.TemporaryDirectory(prefix="mb")
        self.addCleanup(self._bridge_world.cleanup)
        self.bridges = Path(self._bridge_world.name)
        self.cfg = Config(profile="manager", scratch_dir=str(self.scratch),
                          maintenance_deadline_seconds=300,
                          maintenance_transient_retries=1)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def enroll(self, worktree=None, host_session_id="hs-1"):
        """One enrolled context session for a worktree of the repository."""
        folder = Folder(worktree or self.repo)
        identity = {"host": "claude", "host_session_id": host_session_id,
                    "repository_id": repository_identity(folder),
                    "worktree": str(folder.root), "branch": "main",
                    "head": git(folder.root, "rev-parse", "HEAD"),
                    "profile_hash": "p" * 16, "job_id": None, "owner_generation": 0}
        return self.contexts.open_session(identity)

    def seed_events(self, session_id, count=3):
        # event ids are globally unique-indexed, so each session seeds its own.
        tag = session_id.split("-")[-1]
        for index in range(count):
            self.contexts.append_event(session_id, {
                "kind": "worker_call_started", "event_id": f"evt-{tag}-{index}",
                "payload": {"index": index}})
        return count

    def queue(self, executor=None, adapter=None, **overrides):
        return MaintenanceQueue(self.cfg, self.store, executor=executor,
                                adapter=adapter, bridge_dir=str(self.bridges),
                                **overrides)

    def enqueue_task(self, session_id=None, through_seq=3, outputs=("notes",), **kwargs):
        session_id = session_id or self.enroll()["session_id"]
        self.seed_events(session_id, max(through_seq, 1))
        return self.queue(**kwargs).enqueue(session_id, through_seq=through_seq,
                                            outputs=outputs)

    def kinds(self, session_id):
        return [event["kind"] for event in self.contexts.events_after(session_id, 0, 100)]

    def force_running(self, task_id, pid, attempt=1):
        """Simulate a controller that died mid-attempt: state running with the
        given owner pid recorded (row and append-only log, as a live run
        would have committed)."""
        with self.store.db:
            self.store.db.execute(
                "UPDATE maintenance_tasks SET state='running', attempt=?, worker_session=? "
                "WHERE task_id=?",
                (attempt, json.dumps({"pid": pid, "started_at": time.time()}), task_id))
        record = self.queue().task(task_id)
        with self.store.db:
            self.store.db.execute("INSERT INTO maintenance_task_log(task_id, record) VALUES (?,?)",
                                  (task_id, json.dumps(record, sort_keys=True)))


class EnqueueTests(MaintenanceWorld):
    def test_unknown_session_is_refused(self):
        with self.assertRaises(ValueError):
            self.queue().enqueue("nope", through_seq=1)

    def test_through_seq_is_bounded_by_the_sessions_last_event(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        with self.assertRaises(ValueError):
            self.queue().enqueue(session["session_id"], through_seq=3)
        with self.assertRaises(ValueError):
            self.queue().enqueue(session["session_id"], through_seq=0)

    def test_outputs_must_be_a_nonempty_subset_of_the_allowed(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        for outputs in ((), ("bogus",), ("notes", "bogus"), "notes", ("graph",),
                        ("notes", "graph")):
            with self.assertRaises(ValueError):
                self.queue().enqueue(session["session_id"], through_seq=1, outputs=outputs)
        # Task 7a: "graph" joined the allowed outputs, and the stage path is
        # the only one that creates graph tasks.
        self.assertEqual(maintenance.ALLOWED_OUTPUTS, ("notes", "graph"))

    def test_the_task_record_carries_exactly_the_plan_fields(self):
        task = self.enqueue_task(through_seq=2)
        expected = {"schema_version", "task_id", "session_id", "repository_id",
                    "source_range", "accepted_snapshot", "requested_outputs",
                    "access_manifest_hash", "state", "attempt", "worker_session",
                    "artifacts", "error", "worktree", "project_id", "profile_digest",
                    "notes_sync", "created_at", "updated_at"}
        self.assertEqual(set(task), expected)
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["attempt"], 0)
        self.assertIsNone(task["accepted_snapshot"])
        self.assertEqual(task["source_range"], {"from_seq": 1, "through_seq": 2})
        self.assertEqual(task["requested_outputs"], ["notes"])
        self.assertEqual(self.queue().task(task["task_id"])["task_id"], task["task_id"])
        self.assertEqual(maintenance.MAINTENANCE_SCHEMA_VERSION, 1)
        self.assertEqual(maintenance.ALLOWED_OUTPUTS, ("notes", "graph"))

    def test_duplicate_range_returns_the_existing_task(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 4)
        queue = self.queue()
        first = queue.enqueue(session["session_id"], through_seq=4)
        again = queue.enqueue(session["session_id"], through_seq=4)
        self.assertEqual(again["task_id"], first["task_id"])
        self.assertTrue(again["deduplicated"])
        # A covered sub-range deduplicates onto the covering task too.
        sub = queue.enqueue(session["session_id"], through_seq=2)
        self.assertEqual(sub["task_id"], first["task_id"])
        self.assertTrue(sub["deduplicated"])
        self.assertEqual(len(queue.tasks()), 1)

    def test_partly_covered_range_creates_the_remainder_only(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 5)
        queue = self.queue()
        first = queue.enqueue(session["session_id"], through_seq=2)
        second = queue.enqueue(session["session_id"], through_seq=5)
        self.assertNotEqual(second["task_id"], first["task_id"])
        self.assertEqual(second["source_range"], {"from_seq": 3, "through_seq": 5})

    def test_export_is_immutable_and_recorded(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 4)
        task = self.queue().enqueue(session["session_id"], through_seq=3)
        export = Path(task["artifacts"]["export"]["path"])
        self.assertEqual(export, self.store.root / "maintenance" / "exports" / task["task_id"])
        # Regular files only, read-only, no symlinks — and never the checkout.
        self.assertEqual(stat.S_IMODE(export.stat().st_mode), 0o555)
        names = sorted(path.name for path in export.iterdir())
        self.assertEqual(names, ["events.jsonl", "manifest.json"])
        for name in names:
            path = export / name
            self.assertTrue(path.is_file() and not path.is_symlink())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o444)
        events = (export / "events.jsonl").read_text().splitlines()
        self.assertEqual(len(events), 3)
        self.assertEqual([json.loads(line)["payload"] for line in events],
                         [{"index": index} for index in range(3)])
        import hashlib
        manifest = json.loads((export / "manifest.json").read_text())
        content = (export / "events.jsonl").read_bytes()
        self.assertEqual(manifest["files"],
                         [{"path": "events.jsonl",
                           "sha256": hashlib.sha256(content).hexdigest(),
                           "size": len(content)}])
        recorded = task["artifacts"]["export"]["files"]["events.jsonl"]
        self.assertEqual((recorded["sha256"], recorded["size"]),
                         (manifest["files"][0]["sha256"], len(content)))
        self.assertIn("sha256", task["artifacts"]["export"]["files"]["manifest.json"])


class RunTests(MaintenanceWorld):
    def test_maintenance_progresses_while_coding_lock_is_held(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        task = self.queue().enqueue(session["session_id"], through_seq=2)
        # The coding writer lock for this repository is held by another call.
        folder = Folder(self.repo)
        fd = folder.lock(self.store.root / "locks", "a coding call")
        try:
            executor = FakeExecutor()
            result = self.queue(executor=executor).run(task["task_id"])
        finally:
            os.close(fd)
        self.assertEqual(result["state"], "done")
        self.assertEqual(self.queue().task(task["task_id"])["state"], "done")
        self.assertEqual(len(executor.calls), 1)

    def test_duplicate_range_does_not_repeat_note_write(self):
        # The spec's scenario: enqueue the same range twice and a covered
        # sub-range, run every task, and the counting adapter sees one write.
        adapter = CountingAdapter()
        executor = NoteWritingExecutor()
        queue = self.queue(executor=executor, adapter=adapter)
        session = self.enroll()
        self.seed_events(session["session_id"], 4)
        first = queue.enqueue(session["session_id"], through_seq=4)
        again = queue.enqueue(session["session_id"], through_seq=4)
        sub = queue.enqueue(session["session_id"], through_seq=2)
        self.assertEqual(again["task_id"], first["task_id"])
        self.assertTrue(again["deduplicated"] and sub["deduplicated"])
        self.assertEqual(len(queue.tasks()), 1)  # nothing created for either
        for task in queue.tasks():
            self.assertEqual(queue.run(task["task_id"])["state"], "done")
        self.assertEqual(len(adapter.writes), 1)
        self.assertEqual(adapter.writes[0][0], first["project_id"])
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(queue.task(first["task_id"])["notes_sync"], "synced")

    def test_the_production_executor_holds_needs_setup(self):
        # Since 3b-2 the production default is the real Pi executor; with an
        # incomplete configuration it HOLDS naming every missing native
        # piece — never a fallback launch. (This world configures no
        # integration sources, so both native pieces are missing; a machine
        # without pi/node names them too.)
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = self.queue().enqueue(session["session_id"], through_seq=1)
        with mock.patch.object(maintenance.PiMaintenanceExecutor, "zai_key", return_value=None), \
                mock.patch.object(maintenance.shutil, "which", return_value=None):
            result = self.queue().run(task["task_id"])  # no executor injected
        self.assertEqual(result["state"], "held")
        record = self.queue().task(task["task_id"])
        self.assertEqual(record["error"]["kind"], "needs_setup")
        self.assertNotIn("ponytail", record["error"]["missing"])
        self.assertNotIn("pi-memory", record["error"]["missing"])
        self.assertIsInstance(maintenance.PiMaintenanceExecutor(self.cfg, self.store),
                              maintenance.PiMaintenanceExecutor)

    def test_project_lock_busy_leaves_the_task_queued(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=1)
        path = queue.project_lock_path(task["project_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = queue.run(task["task_id"])
            self.assertEqual(result["status"], "project_busy")
            self.assertEqual(queue.task(task["task_id"])["state"], "queued")
        # The lock free again: the same run completes.
        self.assertEqual(queue.run(task["task_id"])["state"], "done")

    def test_one_task_per_project_serializes_runs(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 6)
        queue = self.queue(executor=FakeExecutor())
        first = queue.enqueue(session["session_id"], through_seq=2)
        second = queue.enqueue(session["session_id"], through_seq=4)
        self.assertEqual(queue.run(first["task_id"])["state"], "done")
        self.assertEqual(queue.run(second["task_id"])["state"], "done")
        # ...but two runs of one project never overlap: a held lock refuses.
        path = queue.project_lock_path(first["project_id"])
        with path.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            third = queue.enqueue(session["session_id"], through_seq=6)
            self.assertEqual(queue.run(third["task_id"])["status"], "project_busy")

    def test_manifest_change_before_launch_is_refused(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=1)
        good = queue.build_manifest(queue.task(task["task_id"]))
        mutated = {**good, "read_roots": sorted(set(good["read_roots"]) | {os.path.realpath(self.outside)})}
        with mock.patch.object(queue, "build_manifest", side_effect=[good, mutated]):
            result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "failed")
        record = queue.task(task["task_id"])
        self.assertEqual(record["error"]["kind"], "manifest_changed", record["error"])
        # ...and nothing was launched.
        self.assertEqual(queue.executor.calls, [])

    def test_a_manifest_reaching_the_controller_database_is_rejected(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=1)
        for hostile in (str(self.store.root / "state.sqlite3"), str(self.store.root)):
            good = queue.build_manifest(queue.task(task["task_id"]))
            with mock.patch.object(queue, "build_manifest",
                                   return_value={**good, "write_roots": [hostile],
                                                 "read_roots": [hostile]}):
                # A fresh queued task per refusal attempt.
                fresh = queue.enqueue(session["session_id"], through_seq=1)
                result = queue.run(fresh["task_id"])
            self.assertEqual(result["state"], "failed", hostile)
            self.assertEqual(queue.task(fresh["task_id"])["error"]["kind"], "manifest_invalid")
            self.assertEqual(queue.executor.calls, [])

    def test_deadline_transience_retries_once_then_fails(self):
        self.cfg.maintenance_deadline_seconds = 0.05
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        executor = FakeExecutor(delay=0.2)  # every attempt outruns the deadline
        queue = self.queue(executor=executor)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "failed")
        record = queue.task(task["task_id"])
        self.assertEqual(record["attempt"], 2)  # one automatic transient retry
        self.assertEqual(record["error"]["kind"], "deadline")
        self.assertEqual(len(executor.calls), 2)

    def test_quota_exhaustion_holds_without_retry(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        executor = FakeExecutor(results=[{"status": "failed",
                                          "failure": {"kind": "exhausted",
                                                      "reset_at": 1750000000.0,
                                                      "provider": "zai"}}])
        queue = self.queue(executor=executor)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "held")
        record = queue.task(task["task_id"])
        self.assertEqual(record["attempt"], 1)
        self.assertEqual(record["error"]["kind"], "exhausted")
        self.assertEqual(record["error"]["reset_at"], 1750000000.0)
        self.assertEqual(len(executor.calls), 1)  # never retried

    def test_state_changes_are_controller_events(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=1)
        queue.run(task["task_id"])
        events = self.contexts.events_after(session["session_id"], 0, 100)
        maintenance_events = [event for event in events if event["kind"] == "maintenance_task"]
        states = [event["payload"]["state"] for event in maintenance_events
                  if event["payload"]["task_id"] == task["task_id"]]
        self.assertEqual(states, ["queued", "running", "done"])
        self.assertTrue(all(event["authority"] for event in maintenance_events))

    def test_run_of_a_terminal_task_is_inert(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=2)
        queue.run(task["task_id"])
        again = queue.run(task["task_id"])
        self.assertEqual((again["state"], again["status"]), ("done", "done"))
        self.assertEqual(len(queue.executor.calls), 1)

    def test_run_records_the_manifest_and_profile_digests(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=1)
        queue.run(task["task_id"])
        record = queue.task(task["task_id"])
        # The dispatched manifest is the recorded one, and it validates
        # against the runtime, every protected worktree and the maintenance
        # storage write excuse.
        manifest = queue.executor.calls[0]["manifest"]
        self.assertEqual(record["access_manifest_hash"],
                         maintenance.sandbox.manifest_digest(manifest))
        from agent_harness import sandbox
        import hashlib
        profile = sandbox.maintenance_profile(manifest)
        self.assertEqual(record["profile_digest"],
                         hashlib.sha256(profile.encode()).hexdigest())
        sandbox.validate_maintenance_manifest(manifest, runtime=self.store.root,
                                              protected=queue.protected_paths(record),
                                              maintenance_storage=queue.maintenance_storage_root,
                                              pi_release_root=queue.launch_plan()["pi_release_root"])
        # The attempt's bridge socket is a declared unix service, next to the
        # Z.ai API port and the resolver socket the session needs.
        services = {json.dumps(service, sort_keys=True) for service in manifest["services"]}
        self.assertIn(json.dumps({"kind": "unix",
                                  "path": str(queue.executor.calls[0]["socket_path"])}),
                      services)
        self.assertLess(len(str(queue.executor.calls[0]["socket_path"]).encode()), 104)
        # The export and the project's pi-memory store are the runtime reach,
        # as runtime read roots; on a machine with pi installed the measured
        # launch roots (node, the Pi package, the bundle) join them.
        self.assertIn(record["artifacts"]["export"]["path"],
                      manifest["runtime_read_roots"])
        self.assertIn(str(queue.memory_store_dir(record)),
                      manifest["runtime_read_roots"])
        for root in manifest["runtime_read_roots"]:
            self.assertEqual(str(Path(root).resolve()), root)
        self.assertEqual(set(manifest["read_roots"]),
                         {str((queue.attempt_root / task["task_id"]).resolve()),
                          str(queue.memory_store_dir(record))})


class CrashRecoveryTests(MaintenanceWorld):
    def dead_pid(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        return child.pid

    def test_a_dead_launched_child_is_reconciled(self):
        # 3b-2's recorded owner is the LAUNCHED subprocess (note_child), not
        # the controller: a dead child means a crashed attempt, and a new
        # queue requeues it while attempts remain.
        task = self.enqueue_task(through_seq=1)
        queue = self.queue(executor=FakeExecutor())
        self.force_running(task["task_id"], os.getpid(), attempt=1)  # controller pid
        dead = self.dead_pid()
        queue.note_child(task["task_id"], dead, started_at=time.time())  # the child
        record = queue.task(task["task_id"])
        self.assertEqual(record["worker_session"], {"pid": dead,
                                                    "started_at": record["worker_session"]["started_at"]})
        reopened = self.queue(executor=FakeExecutor())
        self.assertEqual(reopened.task(task["task_id"])["state"], "queued")

    def test_dead_owner_is_requeued_when_attempts_remain(self):
        task = self.enqueue_task(through_seq=1)
        self.force_running(task["task_id"], self.dead_pid(), attempt=1)
        reopened = self.queue()
        record = reopened.task(task["task_id"])
        self.assertEqual(record["state"], "queued")
        events = [event for event in self.contexts.events_after(task["session_id"], 0, 100)
                  if event["kind"] == "maintenance_task"]
        self.assertIn("reconciled", json.dumps(events[-1]["payload"]))

    def test_dead_owner_without_attempts_fails(self):
        self.cfg.maintenance_transient_retries = 0
        task = self.enqueue_task(through_seq=1)
        self.force_running(task["task_id"], self.dead_pid(), attempt=1)
        record = self.queue().task(task["task_id"])
        self.assertEqual(record["state"], "failed")
        self.assertEqual(record["error"]["kind"], "crashed")

    def test_live_owner_is_left_running(self):
        # The controller's own pid (3b-1's recorded owner): alive on every
        # host without consulting ps, so a live attempt is never reconciled.
        task = self.enqueue_task(through_seq=1)
        self.force_running(task["task_id"], os.getpid(), attempt=1)
        record = self.queue().task(task["task_id"])
        self.assertEqual(record["state"], "running")


class OwnerLivenessTests(MaintenanceWorld):
    """Owner identity never comes from argv containment of the controller's
    own pid (its command line never names the task), and every uncertain
    answer counts the owner alive — reconciling a live owner is the
    destructive error. ps is mocked, so these hold on a ps-capable host as
    much as inside a sandbox that denies ps (hermetic, AM-010)."""

    @staticmethod
    def ps_answer(command, elapsed=None):
        answer = mock.Mock(returncode=0)
        answer.stdout = f"{command} {elapsed}\n" if elapsed is not None else f"{command}\n"
        return answer

    def test_the_controllers_own_pid_is_alive_whatever_ps_would_say(self):
        started = time.time()
        # A ps-capable host answering with an argv that does NOT contain the
        # task id (always true for the controller's own command line) must
        # not turn a live controller into a dead owner.
        hostile = self.ps_answer("/usr/local/bin/python3 agent-manager unrelated")
        with mock.patch.object(maintenance.subprocess, "run", return_value=hostile):
            self.assertTrue(maintenance.owner_alive(os.getpid(), "mt-x", started))
        with mock.patch.object(maintenance.subprocess, "run",
                               side_effect=OSError("ps denied")):
            self.assertTrue(maintenance.owner_alive(os.getpid(), "mt-x", started))
        # And ps is not consulted at all for the controller's own pid.
        probe = mock.Mock(side_effect=AssertionError("ps must not run for the "
                                                    "controller's own pid"))
        with mock.patch.object(maintenance.subprocess, "run", probe):
            self.assertTrue(maintenance.owner_alive(os.getpid(), "mt-x", started))

    def test_a_foreign_pid_is_alive_unless_it_demonstrably_predates_the_recording(self):
        # A real, live foreign process (the signal probe must find it); the
        # mocked ps answers carry the identity question.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)   # LIFO: kill first, then reap
        self.addCleanup(child.kill)
        started = time.time() - 3600.0  # the owner recording is an hour old
        recent = self.ps_answer("python3 some-task", "10:00")  # started ~10 min ago
        with mock.patch.object(maintenance.subprocess, "run", return_value=recent):
            self.assertTrue(maintenance.owner_alive(child.pid, "mt-x", started))
        # A process that predates the recording cannot be this attempt's
        # owner: a recycled pid.
        recycled = self.ps_answer("python3 some-task", "2-00:00:00")
        with mock.patch.object(maintenance.subprocess, "run", return_value=recycled):
            self.assertFalse(maintenance.owner_alive(child.pid, "mt-x", started))
        # An argv that names the attempt is the owner whatever the clock
        # says (Task 3b-2's launched-subprocess shape).
        named = self.ps_answer("pi --maintenance mt-x --sandboxed", "2-00:00:00")
        with mock.patch.object(maintenance.subprocess, "run", return_value=named):
            self.assertTrue(maintenance.owner_alive(child.pid, "mt-x", started))
        # ps unavailable, or no start time recorded: alive, never a guess.
        with mock.patch.object(maintenance.subprocess, "run", side_effect=OSError("no ps")):
            self.assertTrue(maintenance.owner_alive(child.pid, "mt-x", started))
        with mock.patch.object(maintenance.subprocess, "run", return_value=recycled):
            self.assertTrue(maintenance.owner_alive(child.pid, "mt-x", None))

    def test_a_gone_pid_is_dead(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(maintenance.owner_alive(child.pid, "mt-x", time.time()))


class WorktreeScopingTests(MaintenanceWorld):
    def setUp(self):
        super().setUp()
        git(self.repo, "worktree", "add", str(self.root / "wt2"), "-b", "wt2")
        self.wt2 = self.root / "wt2"

    def test_conflicting_worktrees_keep_scoped_notes(self):
        adapter = CountingAdapter()
        executor = FakeExecutor()
        queue = self.queue(executor=executor, adapter=adapter)
        sessions = [self.enroll(worktree=self.repo, host_session_id="hs-main"),
                    self.enroll(worktree=self.wt2, host_session_id="hs-wt2")]
        for session in sessions:
            self.seed_events(session["session_id"], 2)
        tasks = [queue.enqueue(session["session_id"], through_seq=2) for session in sessions]
        self.assertNotEqual(tasks[0]["project_id"], tasks[1]["project_id"])
        self.assertEqual(tasks[0]["repository_id"], tasks[1]["repository_id"])
        for task in tasks:
            self.assertEqual(queue.run(task["task_id"])["state"], "done")
        exports = [Path(task["artifacts"]["export"]["path"]) for task in tasks]
        self.assertNotEqual(exports[0], exports[1])
        for task, session in zip(tasks, sessions):
            lines = (Path(task["artifacts"]["export"]["path"]) / "events.jsonl").read_text()
            self.assertIn(session["session_id"], lines)
        # Neither task's bridge can read the other's export.
        for owner, other in ((0, 1), (1, 0)):
            bridge = MaintenanceBridge(queue, tasks[owner]["task_id"], adapter).open()
            self.addCleanup(bridge.close)
            request = {"token": bridge.token, "task_id": tasks[owner]["task_id"]}
            outside = [f"../{exports[other].name}/events.jsonl", str(exports[other] / "events.jsonl")]
            for path in outside:
                self.assertEqual(ask(bridge, {**request, "op": "export.read",
                                              "args": {"path": path}})["status"],
                                 "refused", path)


class BridgeTests(MaintenanceWorld):
    def setUp(self):
        super().setUp()
        self.session = self.enroll()
        self.seed_events(self.session["session_id"], 2)
        self.queue = self.queue(adapter=CountingAdapter())
        self.task = self.queue.enqueue(self.session["session_id"], through_seq=2)

    def bridge(self, adapter=None):
        bridge = MaintenanceBridge(self.queue, self.task["task_id"],
                                   adapter or self.queue.adapter).open()
        self.addCleanup(bridge.close)
        return bridge

    def request(self, bridge, op, args=None, **overrides):
        request = {"token": bridge.token, "task_id": self.task["task_id"],
                   "op": op, "args": args or {}}
        request.update(overrides)
        return ask(bridge, request)

    def test_socket_directory_is_private_short_and_removed(self):
        bridge = MaintenanceBridge(self.queue, self.task["task_id"], self.queue.adapter)
        bridge.open()
        directory, path = bridge.dir, bridge.path
        try:
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertLess(len(str(path).encode()), 104)
        finally:
            bridge.close()
        self.assertFalse(path.exists())
        self.assertFalse(directory.exists())

    def test_wrong_token_is_denied_and_recorded(self):
        bridge = self.bridge()
        response = ask(bridge, {"token": "0" * 64, "task_id": self.task["task_id"],
                                "op": "export.list", "args": {}})
        self.assertEqual(response["status"], "denied")
        self.assertIn("maintenance_bridge_denied", self.kinds(self.session["session_id"]))

    def test_foreign_task_id_is_denied(self):
        bridge = self.bridge()
        response = ask(bridge, {"token": bridge.token, "task_id": "mt-foreigntask",
                                "op": "export.list", "args": {}})
        self.assertEqual(response["status"], "denied")
        self.assertIn("maintenance_bridge_denied", self.kinds(self.session["session_id"]))

    def test_unknown_op_and_malformed_requests_are_refused(self):
        bridge = self.bridge()
        self.assertEqual(self.request(bridge, "export.delete")["status"], "unknown_op")
        self.assertEqual(self.request(bridge, "")["status"], "unknown_op")
        raw = "{not json"
        self.assertEqual(ask(bridge, raw=raw)["status"], "bad_request")
        oversized = json.dumps({"token": bridge.token, "task_id": self.task["task_id"],
                                "op": "export.list", "args": {"pad": "x" * (SIXTY_FOUR_KIB)}})
        self.assertGreater(len(oversized.encode()), SIXTY_FOUR_KIB)
        self.assertEqual(ask(bridge, raw=oversized)["status"], "bad_request")

    def test_project_in_args_is_refused(self):
        bridge = self.bridge()
        for op in ("notes.search", "notes.read", "notes.write", "task.report", "export.read"):
            response = self.request(bridge, op, {"project": "other-project",
                                                 "query": "x", "note_id": "n1",
                                                 "note": {}, "summary": "s", "path": "events.jsonl"})
            self.assertEqual(response["status"], "bad_request", op)
        self.assertEqual(self.queue.adapter.writes, [])

    def test_export_list_and_read_round_trip(self):
        bridge = self.bridge()
        listing = self.request(bridge, "export.list")
        self.assertEqual(listing["status"], "ok")
        self.assertEqual([entry["path"] for entry in listing["files"]],
                         ["events.jsonl", "manifest.json"])
        whole = self.request(bridge, "export.read", {"path": "events.jsonl"})
        self.assertEqual(whole["status"], "ok")
        export = Path(self.task["artifacts"]["export"]["path"])
        self.assertEqual(whole["content"], (export / "events.jsonl").read_text())
        piece = self.request(bridge, "export.read", {"path": "events.jsonl", "offset": 5,
                                                     "limit": 10})
        self.assertEqual(piece["status"], "ok")
        self.assertEqual(piece["content"], (export / "events.jsonl").read_text()[5:15])

    def test_export_read_refuses_traversal_absolute_and_symlinks(self):
        bridge = self.bridge()
        secret = self.root / "secret.txt"
        secret.write_text("a controller secret\n")
        export = Path(self.task["artifacts"]["export"]["path"])
        for path in ("../secret.txt", "../../etc/passwd", str(secret), "/etc/passwd",
                     "", ".", ".."):
            self.assertEqual(self.request(bridge, "export.read", {"path": path})["status"],
                             "refused", path)
        # A symlink planted inside the export directory is refused at open.
        os.chmod(export, 0o700)
        try:
            (export / "planted").symlink_to(secret)
            subdir = export / "sub"
            subdir.mkdir()
            (subdir / "file.txt").write_text("inside\n")
        finally:
            os.chmod(export, 0o555)
        self.assertEqual(self.request(bridge, "export.read", {"path": "planted"})["status"],
                         "refused")
        # A component swapped for a symlink after validation is refused too.
        self.assertEqual(self.request(bridge, "export.read", {"path": "sub/file.txt"})["status"],
                         "ok")
        os.chmod(export, 0o700)
        try:
            (subdir / "file.txt").unlink()
            (subdir / "file.txt").symlink_to(secret)
        finally:
            os.chmod(export, 0o555)
        self.assertEqual(self.request(bridge, "export.read", {"path": "sub/file.txt"})["status"],
                         "refused")

    def test_notes_ops_are_bound_to_the_tasks_project(self):
        adapter = CountingAdapter()
        bridge = self.bridge(adapter)
        self.assertEqual(self.request(bridge, "notes.search", {"query": "greeting",
                                                               "limit": 5})["status"], "ok")
        self.assertEqual(adapter.searches, [(self.task["project_id"], "greeting", 5)])
        self.assertEqual(self.request(bridge, "notes.read", {"note_id": "meetings/2026-01-01"})["status"], "ok")
        self.assertEqual(adapter.reads, [(self.task["project_id"], "meetings/2026-01-01")])
        write = self.request(bridge, "notes.write", {"note": {"id": "n1", "text": "body"},
                                                     "expected_revision": "r1"},
                             mutation_id="mut-1")
        self.assertEqual(write["status"], "ok")
        self.assertEqual(adapter.writes, [(self.task["project_id"], {"id": "n1", "text": "body"}, "r1")])
        # The revision the adapter confirmed is what marks the notes synced.
        self.assertEqual(self.queue.task(self.task["task_id"])["notes_sync"], "synced")

    def test_mutating_ops_need_a_unique_mutation_id(self):
        adapter = CountingAdapter()
        bridge = self.bridge(adapter)
        missing = self.request(bridge, "notes.write", {"note": {"id": "n1"}, "expected_revision": None})
        self.assertEqual(missing["status"], "bad_request")
        report = self.request(bridge, "task.report", {"summary": "did the maintenance"})
        self.assertEqual(report["status"], "bad_request")
        self.assertEqual(adapter.writes, [])
        first = self.request(bridge, "notes.write", {"note": {"id": "n1"}, "expected_revision": None},
                             mutation_id="mut-once")
        self.assertEqual(first["status"], "ok")
        repeat = self.request(bridge, "notes.write", {"note": {"id": "n1"}, "expected_revision": None},
                              mutation_id="mut-once")
        self.assertEqual(repeat["status"], "duplicate_mutation")
        self.assertEqual(len(adapter.writes), 1)

    def test_task_report_is_a_bounded_artifact(self):
        bridge = self.bridge()
        response = self.request(bridge, "task.report", {"summary": "weekly note pass"},
                                mutation_id="report-1")
        self.assertEqual(response["status"], "ok")
        record = self.queue.task(self.task["task_id"])
        artifact = record["artifacts"]["task_report"]
        self.assertLessEqual(artifact["size"], 8192)
        report = Path(artifact["path"])
        self.assertTrue(report.is_file())
        self.assertIn("weekly note pass", report.read_text())
        # A summary past the bound is stored truncated, and nothing about the
        # report changes the task's state or authority.
        state = record["state"]
        big = self.request(bridge, "task.report", {"summary": "y" * 20000},
                           mutation_id="report-2")
        self.assertEqual(big["status"], "ok")
        record = self.queue.task(self.task["task_id"])
        self.assertEqual(record["state"], state)
        self.assertLessEqual(Path(record["artifacts"]["task_report"]["path"]).stat().st_size, 8192)

    def test_unavailable_adapter_reports_unsynced_notes(self):
        bridge = self.bridge(UnavailableMemoryAdapter())
        for op, args in (("notes.search", {"query": "x"}), ("notes.read", {"note_id": "n1"}),
                         ("notes.write", {"note": {"id": "n1"}})):
            overrides = {"mutation_id": f"m-{op}"} if op == "notes.write" else {}
            response = self.request(bridge, op, args, **overrides)
            self.assertEqual(response["status"], "unavailable", op)
        self.assertNotEqual(self.queue.task(self.task["task_id"])["notes_sync"], "synced")

    def test_oversized_response_is_truncated(self):
        bridge = self.bridge(CountingAdapter(note_text="z" * 300000))
        response = self.request(bridge, "notes.read", {"note_id": "big"})
        self.assertEqual(response["status"], "ok")
        self.assertTrue(response["truncated"])
        self.assertLessEqual(len(json.dumps(response).encode()), SIXTY_FOUR_KIB)

    def test_the_token_never_reaches_storage(self):
        bridge = self.bridge()
        self.request(bridge, "export.list")
        self.request(bridge, "notes.read", {"note_id": "n1"}, token=bridge.token)
        mirror = (self.store.root / "context_events.jsonl").read_text()
        self.assertNotIn(bridge.token, mirror)
        with self.store.db:
            rows = self.store.db.execute("SELECT * FROM maintenance_tasks").fetchall()
        self.assertNotIn(bridge.token, json.dumps(rows, default=str))


class UnavailableMemoryTests(MaintenanceWorld):
    """2a's state re-injection keeps working while notes cannot sync."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "cli-home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.scratch),
               maintenance_deadline_seconds=300).save(self.home / "config.json")
        self.store.db.close()
        self.store = Store(self.home / ".runtime")
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with mock.patch.dict(os.environ, {key: "" for key in context.IDENTITY_ENV_KEYS},
                                 clear=False):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        cli.main(["--home", str(self.home), *argv])
                        code = 0
                    except SystemExit as exc:
                        code = exc.code
                    finally:
                        gc.collect()  # finalize cli.main's store while ignored
        return code, out.getvalue(), err.getvalue()

    def test_unavailable_memory_does_not_block_state_reinjection(self):
        # Task 3c: claude-mem is the default backend; pinning its port to a
        # closed loopback port keeps this test hermetic (never the real
        # worker that may run on the host) and the memory unavailable.
        from tests.test_claude_mem import closed_port
        port = closed_port()
        code, out, err = self.run_cli("interactive", "session", "start", "--host", "claude",
                                      "--host-session-id", "hs-1", "--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""), err)
        session_id = json.loads(out)["session_id"]
        self.seed_events(session_id, 2)
        with mock.patch.dict(os.environ, {"CLAUDE_MEM_WORKER_PORT": str(port)},
                             clear=False):
            queue = MaintenanceQueue(self.cfg, self.store, executor=FakeExecutor(),
                                     bridge_dir=str(self.bridges))
            self.assertIsInstance(queue.adapter, UnavailableMemoryAdapter)
            task = queue.enqueue(session_id, through_seq=2)
            result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "done")
        record = queue.task(task["task_id"])
        self.assertEqual(record["notes_sync"], "unavailable")
        # Controller state re-injection is independent of note availability.
        snapshot = self.contexts.snapshot_input(session_id, 2)
        self.assertTrue(snapshot.is_file())
        self.assertEqual(len(snapshot.read_text().splitlines()), 2)
        code, out, err = self.run_cli("interactive", "session", "status")
        # Task 5: the status command also prints the context-pressure line on
        # stderr (stdout stays machine-parseable) — without host usage
        # telemetry it honestly reports the pressure as unknown.
        self.assertEqual(code, 0, err)
        self.assertIn("context pressure: unknown", err)
        self.assertIn("policy decision: none", err)
        status = json.loads(out)
        self.assertEqual(status["session"]["session_id"], session_id)
        self.assertGreaterEqual(status["events"], 2)


class CarryOverTests(MaintenanceWorld):
    """The six 3b-1 review carry-overs this task owns (spec item 4)."""

    def setUp(self):
        super().setUp()
        self.session = self.enroll()
        self.seed_events(self.session["session_id"], 1)
        self.queue = self.queue(adapter=CountingAdapter())
        self.task = self.queue.enqueue(self.session["session_id"], through_seq=1)

    def bridge(self, adapter=None):
        opened = MaintenanceBridge(self.queue, self.task["task_id"],
                                   adapter or self.queue.adapter).open()
        self.addCleanup(opened.close)
        return opened

    def request(self, opened, op, args=None, **overrides):
        request = {"token": opened.token, "task_id": self.task["task_id"],
                   "op": op, "args": args or {}}
        request.update(overrides)
        return ask(opened, request)

    def test_an_event_conflict_cannot_discard_the_row_change(self):
        # (a) _task_event's IntegrityError retry used self.store.db.rollback(),
        # discarding the enclosing transaction's row change. A conflicting
        # event id must cost the EVENT only, never the state change.
        queue = MaintenanceQueue(self.cfg, self.store, executor=FakeExecutor(),
                                 bridge_dir=str(self.bridges))
        task = queue.enqueue(self.session["session_id"], through_seq=1)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO context_events (session_id, seq, schema_version, event_id, job_id,"
                " kind, source, source_cursor, authority, timestamp, payload, artifact_ref)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.session["session_id"], 999, 1,
                 f"{self.session['session_id']}:maintenance_task:{task['task_id']}:2",
                 None, "planted", "test", None, True, time.time(), "{}", None))
        result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "done")
        record = queue.task(task["task_id"])
        self.assertEqual(record["state"], "done", record)  # the change survived
        self.assertEqual(record["attempt"], 1)
        # The planted row is intact and the conflict cost only the event.
        planted = self.store.db.execute(
            "SELECT kind FROM context_events WHERE event_id=?",
            (f"{self.session['session_id']}:maintenance_task:{task['task_id']}:2",)).fetchone()
        self.assertEqual(planted[0], "planted")

    def test_mutation_claims_mirror_and_rebuild(self):
        # (b) maintenance_mutations claims must reach the JSONL mirror and
        # replay in rebuild, or a rebuilt store forgets an at-most-once guard.
        task = self.task
        bridge = self.bridge()
        request = {"token": bridge.token, "task_id": task["task_id"], "op": "notes.write",
                   "args": {"note": {"id": "n1"}, "expected_revision": None},
                   "mutation_id": "mut-mirrored"}
        self.assertEqual(ask(bridge, request)["status"], "ok")
        mirror = (self.store.root / "context_events.jsonl").read_text()
        lines = [json.loads(line) for line in mirror.splitlines()]
        mutations = [line for line in lines if line.get("record") == "maintenance_mutation"]
        self.assertEqual([(line["task_id"], line["mutation_id"]) for line in mutations],
                         [(task["task_id"], "mut-mirrored")], lines)
        with self.store.db:
            self.store.db.execute("DELETE FROM maintenance_mutations")
        self.contexts.rebuild_from_jsonl()
        restored = self.store.db.execute(
            "SELECT mutation_id FROM maintenance_mutations WHERE task_id=?",
            (task["task_id"],)).fetchall()
        self.assertEqual([row[0] for row in restored], ["mut-mirrored"])
        # ...and the replayed claim still refuses the repeat.
        self.assertEqual(ask(bridge, request)["status"], "duplicate_mutation")

    def test_close_swaps_its_serving_state_under_the_serving_lock(self):
        # (c) close() used to swap and read _server/_thread/_serving_store
        # without _serving_lock, so it could race the accept loop's exit.
        # Watched descriptors record whether each swap held the lock.
        watched = {}

        def descriptor(name):
            key = "_watched_" + name

            class Watched:
                def __get__(self, obj, owner=None):
                    return obj.__dict__.get(key)

                def __set__(self, obj, value):
                    lock = obj.__dict__.get("_serving_lock")
                    obj.__dict__.setdefault("_watched_writes", []).append(
                        (name, bool(getattr(lock, "held", False))))
                    obj.__dict__[key] = value
            return Watched()

        class SpyLock:
            def __init__(self):
                self._lock = threading.Lock()
                self.held = False

            def __enter__(self):
                self._lock.acquire()
                self.held = True
                return self

            def __exit__(self, *exc):
                self.held = False
                self._lock.release()

        class WatchedBridge(MaintenanceBridge):
            _server = descriptor("_server")
            _thread = descriptor("_thread")
            _serving_store = descriptor("_serving_store")
            _serving_queue = descriptor("_serving_queue")

        task = self.task
        bridge = WatchedBridge(self.queue, task["task_id"], self.queue.adapter)
        bridge._serving_lock = SpyLock()
        bridge.open()
        try:
            deadline = time.time() + 10
            while bridge._serving_store is None and time.time() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(bridge._serving_store)  # the accept loop started
            bridge.__dict__["_watched_writes"] = []  # only close()'s swaps count
        finally:
            bridge.close()
        writes = bridge.__dict__["_watched_writes"]
        self.assertTrue(writes)  # close() really swapped the serving state
        for name, held in writes:
            self.assertTrue(held, f"{name} was swapped without the serving lock")

    def test_an_invalid_mutation_does_not_burn_its_mutation_id(self):
        # (d) a mutating op's arguments must be validated BEFORE its mutation
        # id is claimed, or a malformed request eats the id.
        adapter = CountingAdapter()
        bridge = self.bridge(adapter)
        invalid = self.request(bridge, "notes.write",
                               {"note": {}, "expected_revision": None}, mutation_id="mut-once")
        self.assertEqual(invalid["status"], "bad_request")
        self.assertEqual(adapter.writes, [])
        valid = self.request(bridge, "notes.write",
                             {"note": {"id": "n1"}, "expected_revision": None},
                             mutation_id="mut-once")
        self.assertEqual(valid["status"], "ok", valid)
        self.assertEqual(len(adapter.writes), 1)


class MirrorTests(MaintenanceWorld):
    def test_the_mirror_carries_task_records(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=1)
        queue.run(task["task_id"])
        mirror = self.store.root / "context_events.jsonl"
        lines = [json.loads(line) for line in mirror.read_text().splitlines()]
        task_lines = [line for line in lines if line.get("record") == "maintenance_task"]
        self.assertGreaterEqual(len(task_lines), 3)  # queued, running, done
        self.assertEqual(task_lines[-1]["state"], "done")
        self.assertTrue(all(isinstance(line["seq"], int) for line in task_lines))
        # A later export never duplicates a line the mirror already carries.
        self.contexts.export()
        again = [json.loads(line) for line in mirror.read_text().splitlines()]
        self.assertEqual([line.get("record") for line in again].count("maintenance_task"),
                         len(task_lines))

    def test_jsonl_rebuild_restores_tasks(self):
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        queue = self.queue(executor=FakeExecutor())
        task = queue.enqueue(session["session_id"], through_seq=2)
        queue.run(task["task_id"])
        with self.store.db:
            self.store.db.execute("DELETE FROM maintenance_tasks")
            self.store.db.execute("DELETE FROM maintenance_task_log")
        self.assertIsNone(queue.task(task["task_id"]))
        rebuilt = self.contexts.rebuild_from_jsonl()
        self.assertGreaterEqual(rebuilt.get("maintenance_tasks", 0), 1)
        record = queue.task(task["task_id"])
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "done")
        self.assertEqual(record["source_range"], {"from_seq": 1, "through_seq": 2})
        # Idempotent: rebuilding again inserts nothing new.
        self.contexts.rebuild_from_jsonl()
        self.assertEqual(len(queue.tasks()), 1)


class MaintenanceCliTests(MaintenanceWorld):
    def setUp(self):
        super().setUp()
        self.home = self.root / "cli-home"
        self.home.mkdir()
        Config(profile="manager", scratch_dir=str(self.scratch)).save(self.home / "config.json")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
                finally:
                    gc.collect()  # finalize cli.main's store while ignored
        return code, out.getvalue(), err.getvalue()

    def test_status_lists_tasks_and_adapter_availability(self):
        self.store.db.close()
        store = Store(self.home / ".runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        identity = {"host": "claude", "host_session_id": "hs-1",
                    "repository_id": repository_identity(Folder(self.repo)),
                    "worktree": str(Folder(self.repo).root), "branch": "main",
                    "head": git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"], {"kind": "worker_call_started",
                                                      "event_id": "e1", "payload": {}})
        # Task 3c: the default adapter health-probes claude-mem; a pinned
        # closed port keeps this hermetic and the adapter honestly offline.
        from tests.test_claude_mem import closed_port
        with mock.patch.dict(os.environ, {"CLAUDE_MEM_WORKER_PORT": str(closed_port())},
                             clear=False):
            queue = MaintenanceQueue(self.cfg, store, bridge_dir=str(self.bridges))
            task = queue.enqueue(session["session_id"], through_seq=1)
            code, out, err = self.run_cli("maintenance", "status", "--json")
        self.assertEqual((code, err), (0, ""), err)
        report = json.loads(out)
        self.assertEqual(len(report["tasks"]), 1)
        entry = report["tasks"][0]
        self.assertEqual(entry["task_id"], task["task_id"])
        for field in ("state", "source_range", "requested_outputs", "attempt",
                      "access_manifest_hash", "error", "notes_sync"):
            self.assertIn(field, entry)
        self.assertFalse(report["adapter"]["available"])
        # Read-only: no lock directory, no lock file, nothing dispatched.
        self.assertFalse((self.home / ".runtime" / "maintenance" / "locks").exists())

    def test_plain_status_names_each_task(self):
        self.store.db.close()
        store = Store(self.home / ".runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        identity = {"host": "claude", "host_session_id": "hs-1",
                    "repository_id": repository_identity(Folder(self.repo)),
                    "worktree": str(Folder(self.repo).root), "branch": "main",
                    "head": git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"], {"kind": "worker_call_started",
                                                      "event_id": "e1", "payload": {}})
        task = MaintenanceQueue(self.cfg, store, bridge_dir=str(self.bridges)).enqueue(
            session["session_id"], through_seq=1)
        code, out, err = self.run_cli("maintenance", "status")
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn(task["task_id"], out)
        self.assertIn("queued", out)

    def test_status_on_a_fresh_runtime_is_empty(self):
        code, out, err = self.run_cli("maintenance", "status", "--json")
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(json.loads(out)["tasks"], [])


# A stand-in for the real Pi: the executor drives it exactly as it drives Pi
# (argv, env, stdin prompt, deadline, process group), it speaks the real
# bridge protocol with the real token from its environment and prints one
# Pi-shaped agent_end line, so everything except sandbox-exec and the model
# call is the production path.
FAKE_PI_SCRIPT = """
import json, os, socket, sys
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.connect(os.environ["AGENT_MANAGER_MAINTENANCE_SOCKET"])
def ask(request):
    client.sendall(json.dumps(request).encode() + b"\\n")
    data = b""
    while not data.endswith(b"\\n"):
        chunk = client.recv(65536)
        if not chunk:
            break
        data += chunk
    return json.loads(data.decode())
token = os.environ["AGENT_MANAGER_MAINTENANCE_TOKEN"]
task = os.environ["AGENT_MANAGER_MAINTENANCE_TASK"]
listing = ask({"token": token, "task_id": task, "op": "export.list", "args": {}})
assert listing["status"] == "ok", listing
if len(sys.argv) > 1 and sys.argv[1] == "quota":
    print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant",
        "content": [{"type": "text", "text": "no"}], "stopReason": "error",
        "errorMessage": '{"error": {"code": "1310", "message": '
        '"Weekly/Monthly Limit Exhausted. Your limit will reset at '
        '2026-11-08 00:00:00"}}', "provider": "zai", "model": "glm-5.3"}]}))
    sys.exit(0)
if len(sys.argv) > 1 and sys.argv[1] == "extfail":
    sys.stderr.write('Error: Failed to load extension "/w/runtime/integration-bundles/d'
                     '/pi-memory/extensions/pi-memory/index.ts": Failed to load '
                     'extension: fixture is not defined\\n'
                     'Hint: Start without extensions using "pi -ne".\\n')
    sys.exit(1)
if len(sys.argv) > 1 and sys.argv[1] == "envprobe":
    with open("env-probe.json", "w") as probe:
        json.dump({"HOME": os.environ.get("HOME"), "TMPDIR": os.environ.get("TMPDIR"),
                   "cwd": os.getcwd()}, probe)
noreport = len(sys.argv) > 1 and sys.argv[1] == "noreport"
if not noreport:
    report = ask({"token": token, "task_id": task, "op": "task.report",
                  "args": {"summary": "maintenance pass: one decision recorded"},
                  "mutation_id": "report-" + task})
    assert report["status"] == "ok", report
client.close()
print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant",
    "content": [{"type": "text", "text": "done"}], "stopReason": "stop",
    "provider": "zai", "model": "glm-5.3",
    "usage": {"input": 11, "output": 7, "totalTokens": 18}}]}))
"""


def require_installed_pi(case):
    """Skip `case` unless the real Pi is installed and resolvable (Publish 5).

    The maintenance launch plan resolves the installed package — bundle
    entry, release and read roots — before anything launches, so on a host
    without it (a clean runner: GitHub Actions, ci_like_suite.sh) every
    launch test would hold with needs_setup instead of exercising the path
    it measures. The same gate, and the same reasons, as the resolver's own
    real-install probe below.
    """
    from agent_harness.providers import PiPackageError, resolve_pi_package
    real = os.environ.get("AGENT_MANAGER_TEST_PI_BIN") or shutil.which("pi")
    if not real:
        case.skipTest("Requires an installed Pi: the launch plan resolves the real package")
    try:
        resolve_pi_package(real)
    except PiPackageError as exc:
        case.skipTest(f"Installed Pi is not resolvable: {exc}")


class PiPackageResolutionTests(unittest.TestCase):
    """Stage 5 (s5-pi-managed-install): the one Pi package resolver, given
    `pi_bin`, names the real package directory and version for BOTH installed
    layouts — the Homebrew/npm global symlink and Pi's self-managed launcher —
    realpath'ing everything and refusing anything else. All layouts here are
    task-owned fakes; the real install is probed read-only (never auth.json).
    Lives in this acceptance-checked module (not tests/test_providers.py)
    because the controller's verified run executes exactly this list — and
    maintenance_launch_plan below is the resolver's production consumer."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    # -- fixtures ------------------------------------------------------

    def npm_global_layout(self, base, version="1.4.0"):
        """The Homebrew/npm-global shape: <base>/bin/pi is a symlink into
        <base>/lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js."""
        package = base / "lib" / "node_modules" / "@earendil-works" / "pi-coding-agent"
        entry = package / "dist" / "bundle" / "cli.js"
        entry.parent.mkdir(parents=True)
        entry.write_text("#!/usr/bin/env node\n")
        entry.chmod(0o755)
        (package / "package.json").write_text(json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "version": version}))
        (base / "bin").mkdir(parents=True)
        pi = base / "bin" / "pi"
        pi.symlink_to(os.path.relpath(entry, pi.parent))
        pi_target = base / "user-bin" / "pi"
        pi_target.parent.mkdir()
        pi_target.symlink_to(pi)  # a PATH spelling may chain links
        return pi_target

    def managed_layout(self, agent_dir, version="9.8.7", executable=True):
        """The self-managed shape (the real launcher's own protocol):
        <agent>/bin/pi is a POSIX script, <agent>/install/current-version holds
        the version, and <agent>/install/releases/<v>/node_modules/.bin/pi links
        into the package."""
        release = agent_dir / "install" / "releases" / version
        node_modules = release / "node_modules"
        package = node_modules / "@earendil-works" / "pi-coding-agent"
        entry = package / "dist" / "bundle" / "cli.js"
        entry.parent.mkdir(parents=True)
        entry.write_text("#!/usr/bin/env node\n")
        entry.chmod(0o755 if executable else 0o644)
        (package / "package.json").write_text(json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "version": version}))
        dotbin = node_modules / ".bin" / "pi"
        dotbin.parent.mkdir()
        dotbin.symlink_to(os.path.relpath(entry, dotbin.parent))
        (agent_dir / "bin").mkdir(parents=True)
        pi = agent_dir / "bin" / "pi"
        pi.write_text('#!/bin/sh\nexec nothing\n')
        pi.chmod(0o755)
        (agent_dir / "install" / "current-version").write_text(version + "\n")
        return pi

    # -- the npm-global (Homebrew) layout ---------------------------------

    def test_npm_global_symlink_resolves_the_package_and_version(self):
        from agent_harness.providers import resolve_pi_package
        pi = self.npm_global_layout(self.root / "brew", version="1.4.0")
        resolved = resolve_pi_package(str(pi))
        package = (self.root / "brew" / "lib" / "node_modules" / "@earendil-works"
                   / "pi-coding-agent").resolve()
        self.assertEqual(resolved["layout"], "npm-global")
        self.assertEqual(resolved["package_dir"], str(package))
        self.assertEqual(resolved["bundle_entry"], str((package / "dist/bundle/cli.js").resolve()))
        self.assertEqual(resolved["version"], "1.4.0")
        self.assertEqual(resolved["read_root"], str(package))
        self.assertIsNone(resolved["release_dir"])

    # -- the self-managed layout ------------------------------------------

    def test_managed_launcher_resolves_the_current_release(self):
        from agent_harness.providers import resolve_pi_package
        agent = self.root / "agent-home" / ".pi" / "agent"
        pi = self.managed_layout(agent, version="9.8.7")
        # The PATH spelling chains links onto the launcher, as ~/.local/bin/pi
        # does on the host.
        spelling = self.root / "local-bin" / "pi"
        spelling.parent.mkdir()
        spelling.symlink_to(pi)
        resolved = resolve_pi_package(str(spelling))
        release = (agent / "install" / "releases" / "9.8.7").resolve()
        package = (release / "node_modules" / "@earendil-works" / "pi-coding-agent").resolve()
        self.assertEqual(resolved["layout"], "self-managed")
        self.assertEqual(resolved["version"], "9.8.7")
        self.assertEqual(resolved["release_dir"], str(release))
        self.assertEqual(resolved["package_dir"], str(package))
        self.assertEqual(resolved["bundle_entry"], str((package / "dist/bundle/cli.js").resolve()))
        # The read root is the realpath'd RELEASE directory (Pi's own code),
        # never ~/.pi/agent/bin or the rest of ~/.pi.
        self.assertEqual(resolved["read_root"], str(release))

    def test_managed_version_file_follows_the_launchers_own_rules(self):
        from agent_harness.providers import PiPackageError, resolve_pi_package
        agent = self.root / "agent"
        pi = self.managed_layout(agent, version="9.8.7")
        current = agent / "install" / "current-version"
        # The launcher reads ONE line and validates the character rule
        # [0-9A-Za-z._+-], refusing empty, dot names and anything else.
        for bad in ("", ".", "..", "1.5.0/../1.5.0", "1.5.0 beta", '1\\.5\\.0\n'):
            current.write_text(bad)
            with self.assertRaises(PiPackageError, msg=repr(bad)):
                resolve_pi_package(str(pi))
        # A file whose FIRST line is a valid version resolves (read stops at
        # the newline, exactly like `IFS= read -r`).
        current.write_text("9.8.7\nextra line\n")
        self.assertEqual(resolve_pi_package(str(pi))["version"], "9.8.7")

    def test_managed_release_pieces_must_exist(self):
        from agent_harness.providers import PiPackageError, resolve_pi_package
        agent = self.root / "agent"
        pi = self.managed_layout(agent, version="9.8.7")
        # A version with no release directory installed.
        (agent / "install" / "current-version").write_text("0.0.1\n")
        with self.assertRaises(PiPackageError):
            resolve_pi_package(str(pi))
        (agent / "install" / "current-version").write_text("9.8.7\n")
        # A release whose .bin/pi target is not executable.
        entry = agent / "install/releases/9.8.7/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
        entry.chmod(0o644)
        with self.assertRaises(PiPackageError):
            resolve_pi_package(str(pi))
        entry.chmod(0o755)
        # A package without Pi's package.json name is not the Pi package.
        (agent / "install/releases/9.8.7/node_modules/@earendil-works/pi-coding-agent"
         / "package.json").write_text(json.dumps({"name": "other", "version": "9.8.7"}))
        with self.assertRaises(PiPackageError):
            resolve_pi_package(str(pi))

    def test_a_foreign_script_refuses_rather_than_guessing(self):
        from agent_harness.providers import PiPackageError, resolve_pi_package
        script = self.root / "stranger" / "bin" / "pi"
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/sh\necho not pi\n")
        script.chmod(0o755)
        with self.assertRaises(PiPackageError) as caught:
            resolve_pi_package(str(script))
        self.assertIn("Pi", str(caught.exception))

    def test_an_unfindable_pi_names_the_missing_binary(self):
        from agent_harness.providers import PiPackageError, resolve_pi_package
        with self.assertRaises(PiPackageError) as caught:
            resolve_pi_package(str(self.root / "nowhere" / "pi"))
        self.assertIn("pi", str(caught.exception).lower())

    def test_the_real_install_resolves_read_only(self):
        """The real installed Pi resolves through the same resolver (current
        layout: self-managed 1.5.0). Reads only the install layout — the
        launcher, current-version, release dir names, package.json — never
        auth.json or any other ~/.pi secret."""
        from agent_harness.providers import resolve_pi_package
        require_installed_pi(self)
        real = os.environ.get("AGENT_MANAGER_TEST_PI_BIN") or shutil.which("pi")
        resolved = resolve_pi_package(real)
        version_file = Path(resolved["release_dir"]).name if resolved["release_dir"] else None
        if resolved["layout"] == "self-managed":
            self.assertEqual(resolved["version"], version_file)
            agent_dir = Path(resolved["launcher"]).parent.parent
            self.assertEqual(Path(resolved["read_root"]),
                             (agent_dir / "install/releases" / resolved["version"]).resolve())
        self.assertTrue((Path(resolved["package_dir"]) / "package.json").is_file())
        self.assertTrue(Path(resolved["bundle_entry"]).is_file())


class MaintenanceLaunchTests(MaintenanceWorld):
    """Stage 5 Task 3b-2: the real Pi maintenance launch, minus the pieces a
    worker sandbox cannot run (sandbox-exec itself and the model call). Every
    key here is a fake; nothing under the real ~/.pi is ever read."""

    FAKE_KEY = "zai-fake-key-0123456789abcdef-fake"

    def setUp(self):
        super().setUp()
        # Fixture integration sources shaped like the real ones (the ponytail
        # pi-extension plus the hooks and skill text it loads, the pi-memory
        # extension/CLI/lib), a fake user auth.json holding ONLY a fake key,
        # and a fake "global" pi-memory dir the manifest must protect.
        sources = {}
        for package in ("ecc", "superpowers", "ponytail", "pi_memory"):
            source = self.root / "sources" / package
            source.mkdir(parents=True)
            sources[package] = str(source)
        pony = Path(sources["ponytail"])
        (pony / "pi-extension").mkdir()
        (pony / "pi-extension/index.js").write_text("export default function(pi) {}\n")
        hooks = pony / "hooks"
        hooks.mkdir()
        (hooks / "ponytail-config.js").write_text("export const DEFAULT_MODE = 'full';\n")
        (hooks / "ponytail-instructions.js").write_text("export const getPonytailInstructions = () => '';\n")
        skill = pony / "skills/ponytail"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: ponytail\ndescription: rules\n---\nPonytail rules.\n")
        memory = Path(sources["pi_memory"])
        for relative in ("extensions/pi-memory/index.ts", "extensions/pi-memory/tools.json",
                         "bin/memory", "lib/memlib.py", "lib/schema.sql",
                         "prompts/inject.jinja2"):
            path = memory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture\n")
        (memory / "bin/memory").chmod(0o700)
        self.auth = self.root / "auth-home" / ".pi" / "agent"
        self.auth.mkdir(parents=True)
        (self.auth / "auth.json").write_text(json.dumps(
            {"zai": {"type": "api_key", "key": self.FAKE_KEY}}))
        self.global_memory = self.root / "global-pi-memory"
        self.global_memory.mkdir()
        self.canary_dir = self.root / "canary-space"
        self.canary_dir.mkdir()
        self.launch_cfg = Config(profile="manager", scratch_dir=str(self.scratch),
                                 integration_mode="superpowers",
                                 integration_sources=sources,
                                 memory_dir=str(self.global_memory),
                                 maintenance_deadline_seconds=300,
                                 maintenance_transient_retries=1)
        self.cfg = self.launch_cfg  # the queue the launch tests drive

    def executor(self, cfg=None, **overrides):
        from agent_harness.maintenance import PiMaintenanceExecutor
        return PiMaintenanceExecutor(cfg or self.launch_cfg, self.store,
                                     auth_path=self.auth / "auth.json",
                                     canary_dir=self.canary_dir, **overrides)

    def fake_pi_argv(self, mode="ok"):
        return [sys.executable, "-B", "-c", FAKE_PI_SCRIPT, mode]

    def launch_with_fake_pi(self, queue, mode="ok", **run_kwargs):
        """Run one task through the real executor with sandbox-exec replaced
        by the fake Pi interpreter line (everything else is the real path)."""
        argv = self.fake_pi_argv(mode)
        with mock.patch.object(maintenance.sandbox, "maintenance_command",
                               return_value=list(argv)):
            return queue.run(**run_kwargs)

    def launch_queue(self):
        return self.queue(executor=self.executor(), adapter=CountingAdapter())

    # -- the plan ------------------------------------------------------

    def test_the_queue_defaults_to_the_pi_executor(self):
        self.assertIsInstance(self.launch_queue().executor,
                              maintenance.PiMaintenanceExecutor)

    def test_the_plan_resolves_the_installed_pi_through_the_one_resolver(self):
        require_installed_pi(self)
        # s5-pi-managed-install: the launch plan resolves the REAL installed
        # Pi through the one resolver (both layouts); argv runs node on the
        # realpath'd bundle entry (the launcher is bypassed), and the
        # manifest's only ~/.pi read root is the resolved release slice.
        from agent_harness.providers import resolve_pi_package
        queue = self.launch_queue()
        plan = queue.launch_plan()
        self.assertEqual(plan["missing"], [], plan["missing"])
        resolved = resolve_pi_package(self.launch_cfg.pi_bin)
        self.assertEqual(plan["pi"], resolved["bundle_entry"])
        self.assertEqual(plan["package_dir"], resolved["package_dir"])
        self.assertEqual(plan["pi_layout"], resolved["layout"])
        self.assertEqual(plan["pi_version"], resolved["version"])
        self.assertEqual(plan["pi_read_root"], resolved["read_root"])
        self.assertEqual(plan["pi_release_root"], resolved["release_dir"])
        # Only roots the read root does not already cover may be added for
        # the release's .node addons (on this host: none — every measured
        # addon root sits inside the release).
        for root in plan["addon_roots"]:
            self.assertNotEqual(root, plan["pi_read_root"])
            self.assertFalse(root.startswith(plan["pi_read_root"] + os.sep), root)
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        manifest = queue.build_manifest(task)
        self.assertIn(plan["pi_read_root"], manifest["runtime_read_roots"])
        home_pi = str((Path.home() / ".pi").resolve())
        inside_pi = [root for root in manifest["runtime_read_roots"]
                     if root == home_pi or root.startswith(home_pi + os.sep)]
        allowed = [root for root in inside_pi
                   if root == plan["pi_read_root"]
                   or root.startswith(plan["pi_read_root"] + os.sep)]
        self.assertEqual(inside_pi, allowed,
                         "the only ~/.pi read roots are the resolved release slice")
        argv = providers.pi_maintenance_argv(plan, queue.attempt_root / task["task_id"])
        self.assertEqual(argv[1], plan["pi"])

    def test_the_launch_bypasses_the_managed_launcher_and_its_env(self):
        require_installed_pi(self)
        # argv[0]/argv[1] are node and the release's bundle entry — never the
        # POSIX launcher — and the child env never claims a managed install
        # (PI_MANAGED_INSTALL_ROOT unset: without it Pi runs as a plain
        # package and reads nothing else under ~/.pi).
        queue = self.launch_queue()
        plan = queue.launch_plan()
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        task = queue.enqueue(session["session_id"], through_seq=2)
        captured = {}

        def capture_command(manifest, argv, **kwargs):
            captured["argv"], captured["kwargs"] = list(argv), kwargs
            return list(self.fake_pi_argv("envprobe"))

        with mock.patch.object(maintenance.sandbox, "maintenance_command",
                               side_effect=capture_command):
            result = queue.run(task_id=task["task_id"])
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(captured["argv"][0], plan["node"])
        self.assertEqual(captured["argv"][1], plan["pi"])
        self.assertNotEqual(captured["argv"][1], plan.get("pi_launcher"))
        # The exemption the controller validated travels to the launch.
        self.assertEqual(captured["kwargs"].get("pi_release_root"), plan["pi_release_root"])
        probe = json.loads((queue.attempt_root / task["task_id"] / "env-probe.json").read_text())
        self.assertNotIn("PI_MANAGED_INSTALL_ROOT", probe)

    def test_a_dependency_needing_a_protected_root_holds_needs_setup(self):
        # s5-pi-managed-install scope 3: a manifest the controller cannot
        # build because a dependency needs a protected root HOLDS with
        # needs_setup naming the root — never "failed". Here the fake
        # self-managed install's release directory sits inside the protected
        # repository worktree.
        agent = self.repo / "fake-managed" / "agent"
        release = agent / "install" / "releases" / "9.8.7"
        package = release / "node_modules" / "@earendil-works" / "pi-coding-agent"
        entry = package / "dist" / "bundle" / "cli.js"
        entry.parent.mkdir(parents=True)
        entry.write_text("#!/usr/bin/env node\n")
        entry.chmod(0o755)
        (package / "package.json").write_text(json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "version": "9.8.7"}))
        dotbin = release / "node_modules" / ".bin" / "pi"
        dotbin.parent.mkdir(parents=True)
        dotbin.symlink_to(os.path.relpath(entry, dotbin.parent))
        (agent / "bin").mkdir(parents=True)
        launcher = agent / "bin" / "pi"
        launcher.write_text("#!/bin/sh\nexec nothing\n")
        launcher.chmod(0o755)
        (agent / "install" / "current-version").write_text("9.8.7\n")
        cfg = Config(profile="manager", scratch_dir=str(self.scratch),
                     integration_mode="superpowers",
                     integration_sources=dict(self.launch_cfg.integration_sources),
                     memory_dir=str(self.global_memory), pi_bin=str(launcher),
                     maintenance_deadline_seconds=300,
                     maintenance_transient_retries=1)
        # One cfg for the queue AND its executor (the production shape), so
        # the plan, manifest and validation all resolve the fake install.
        self.cfg = cfg
        queue = self.queue(executor=self.executor(cfg))
        session = self.enroll(host_session_id="hs-protected-root")
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = queue.run(task_id=task["task_id"])
        self.assertEqual(result["state"], "held", result)
        self.assertNotEqual(result["state"], "failed")
        record = queue.task(task["task_id"])
        self.assertEqual(record["state"], "held")
        self.assertEqual(record["error"]["kind"], "needs_setup")
        self.assertIn(str(release.resolve()), record["error"]["missing"])

    def test_a_bundle_integration_error_holds_needs_setup_not_a_keyerror(self):
        # Review fix (s5-pi-managed-install round 2): maintenance_bundle can
        # RAISE IntegrationError on reachable host states — 'Pinned
        # integration source changed' after an interrupted bundle write, an
        # unreadable required source — and maintenance_launch_plan answers
        # with its early `missing` plan. That plan must carry the FULL plan
        # shape (the resolver keys build_manifest indexes directly), so the
        # run HOLDS with needs_setup naming the bundle — the documented
        # contract that held at the base commit — instead of a KeyError
        # escaping MaintenanceQueue.run().
        from agent_harness import integrations
        queue = self.launch_queue()
        session = self.enroll(host_session_id="hs-bundle-error")
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        healthy = maintenance.maintenance_launch_plan(self.launch_cfg, self.store.root)
        with mock.patch.object(
                integrations.Integrations, "maintenance_bundle",
                side_effect=integrations.IntegrationError(
                    "Pinned integration source changed: "
                    "runtime/integration-bundles/.../maintenance/maintenance_extension.ts")):
            broken = maintenance.maintenance_launch_plan(self.launch_cfg, self.store.root)
            # One shape: the early plan carries every key the healthy one
            # does, so the two shapes cannot drift apart again.
            self.assertEqual(sorted(broken), sorted(healthy))
            self.assertIn("pi_read_root", broken)
            self.assertIn("addon_roots", broken)
            result = queue.run(task_id=task["task_id"])
        self.assertEqual(result["state"], "held", result)
        record = queue.task(task["task_id"])
        self.assertEqual(record["state"], "held")
        self.assertEqual(record["error"]["kind"], "needs_setup")
        self.assertIn("maintenance integration bundle", record["error"]["missing"])
        self.assertIn("Pinned integration source changed", record["error"]["missing"])

    def test_an_unresolvable_pi_holds_the_plan_with_needs_setup(self):
        # The resolver's refusal path at PLAN level: a pi_bin matching
        # NEITHER installed layout names the package in `missing` (the
        # executor's needs_setup hold) instead of guessing a package
        # directory — never a silent ~/.pi/agent/bin-style fallback.
        stranger = self.root / "stranger-bin" / "pi"
        stranger.parent.mkdir(parents=True)
        stranger.write_text("#!/bin/sh\necho not pi\n")
        stranger.chmod(0o755)
        cfg = Config(profile="manager", scratch_dir=str(self.scratch),
                     integration_mode="superpowers",
                     integration_sources=dict(self.launch_cfg.integration_sources),
                     memory_dir=str(self.global_memory), pi_bin=str(stranger),
                     maintenance_deadline_seconds=300,
                     maintenance_transient_retries=1)
        plan = maintenance.maintenance_launch_plan(cfg, self.store.root)
        self.assertTrue(any(item.startswith("pi package:") for item in plan["missing"]),
                        plan["missing"])
        self.assertIsNone(plan["pi"])
        self.assertIsNone(plan["pi_read_root"])
        self.assertEqual(plan["addon_roots"], [])
        # The queue holds the task on it, never launches.
        self.cfg = cfg
        queue = self.queue(executor=self.executor(cfg))
        session = self.enroll(host_session_id="hs-stranger-pi")
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = queue.run(task_id=task["task_id"])
        self.assertEqual(result["state"], "held", result)
        error = queue.task(task["task_id"])["error"]
        self.assertEqual(error["kind"], "needs_setup")
        self.assertIn("pi package:", error["missing"])

    def test_missing_optional_native_pieces_do_not_hold(self):
        require_installed_pi(self)
        for broken, name in (("ponytail", "ponytail"), ("pi_memory", "pi-memory")):
            sources = dict(self.launch_cfg.integration_sources)
            sources[broken] = str(Path(sources[broken]) / "missing")
            cfg = Config(profile="manager", scratch_dir=str(self.scratch),
                         integration_mode="superpowers", integration_sources=sources,
                         memory_dir=str(self.global_memory))
            queue = self.queue(executor=self.executor(cfg))
            session = self.enroll(host_session_id=f"hs-{broken}")
            self.seed_events(session["session_id"], 1)
            task = queue.enqueue(session["session_id"], through_seq=1)
            result = self.launch_with_fake_pi(queue, task_id=task["task_id"])
            self.assertEqual(result["state"], "done", (name, result))

    def test_a_missing_zai_key_holds_with_needs_setup(self):
        require_installed_pi(self)
        (self.auth / "auth.json").unlink()
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = self.launch_with_fake_pi(queue, task_id=task["task_id"])
        self.assertEqual(result["state"], "held")
        error = queue.task(task["task_id"])["error"]
        self.assertEqual(error["kind"], "needs_setup")
        self.assertIn("zai", error["missing"])

    # -- argv, env, private configuration ------------------------------

    def test_the_launch_argv_pins_the_identity_and_disables_everything(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        plan = maintenance.maintenance_launch_plan(self.launch_cfg, self.store.root)
        self.assertEqual(plan["missing"], [])
        argv = maintenance.pi_maintenance_argv(plan, queue.attempt_root / task["task_id"])
        self.assertEqual(argv[:2], [plan["node"], plan["pi"]])  # no shebang/PATH reliance
        flags = [flag for flag in argv if flag.startswith("--")]
        for required in ("--provider", "--model", "--thinking", "--mode", "--print",
                         "--no-extensions", "--no-skills", "--no-prompt-templates",
                         "--no-themes", "--no-context-files", "--no-approve",
                         "--no-builtin-tools", "--session-dir"):
            self.assertIn(required, flags, required)
        pairs = dict(zip(argv, argv[1:]))
        self.assertEqual((pairs["--provider"], pairs["--model"], pairs["--thinking"],
                          pairs["--mode"]), ("zai", "glm-5.3", "max", "json"))
        extensions = [argv[index + 1] for index, flag in enumerate(argv) if flag == "-e"]
        self.assertEqual(len(extensions), 3, argv)
        for extension in extensions:
            self.assertTrue(str(extension).startswith(plan["bundle"]), extension)
        self.assertNotIn("--tools", flags)      # no built-in tools at all
        self.assertNotIn(self.FAKE_KEY, " ".join(argv))

    def test_private_pi_configuration_is_minimal_and_secret_free(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        task = queue.enqueue(session["session_id"], through_seq=2)
        self.launch_with_fake_pi(queue, task_id=task["task_id"])
        attempt = queue.attempt_root / task["task_id"]
        agent = attempt / "pi-agent"
        # A minimal settings.json (measured: nothing beyond argv+env is needed),
        # and NEVER an auth.json in the private dir.
        self.assertEqual(json.loads((agent / "settings.json").read_text()), {})
        self.assertFalse((agent / "auth.json").exists())
        self.assertTrue((attempt / "sessions").is_dir())
        record = queue.task(task["task_id"])
        self.assertEqual(record["state"], "done")

    def test_home_and_tmpdir_sit_inside_the_attempt_scratch(self):
        require_installed_pi(self)
        # 3b-2 review carry-over: this world's pi-memory store (<runtime>
        # /maintenance/pi-memory/<project>) sorts BEFORE the attempt scratch
        # (<scratch>/<task>), so the lexicographically-first write root is the
        # store — and the child's HOME/TMPDIR must still sit inside the task's
        # own attempt scratch, because the executor pins it explicitly.
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        task = queue.enqueue(session["session_id"], through_seq=2)
        result = self.launch_with_fake_pi(queue, mode="envprobe",
                                          task_id=task["task_id"])
        self.assertEqual(result["state"], "done", result)
        attempt = (queue.attempt_root / task["task_id"]).resolve()
        store_dir = queue.memory_store_dir(queue.task(task["task_id"])).resolve()
        self.assertLess(str(store_dir), str(attempt),
                        "the fixture must really put the store first")
        probe = json.loads((attempt / "env-probe.json").read_text())
        self.assertEqual(probe["cwd"], str(attempt))
        self.assertTrue(probe["HOME"].startswith(str(attempt)), probe)
        self.assertTrue(probe["TMPDIR"].startswith(str(attempt)), probe)
        self.assertNotIn("pi-memory", probe["HOME"])
        self.assertNotIn("pi-memory", probe["TMPDIR"])


    def test_the_manifest_declares_the_measured_roots_and_services(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        manifest = queue.build_manifest(task)
        plan = maintenance.maintenance_launch_plan(self.launch_cfg, self.store.root)
        attempt = str((queue.attempt_root / task["task_id"]).resolve())
        store_dir = str((queue.memory_store_dir(task)).resolve())
        self.assertEqual(manifest["read_roots"], sorted({attempt, store_dir}))
        self.assertEqual(manifest["write_roots"], sorted({attempt, store_dir}))
        export = task["artifacts"]["export"]["path"]
        self.assertIn(export, manifest["runtime_read_roots"])
        self.assertIn(plan["pi_read_root"], manifest["runtime_read_roots"])
        self.assertIn(plan["bundle"], manifest["runtime_read_roots"])
        for root in plan["node_roots"]:
            self.assertIn(root, manifest["runtime_read_roots"])
        services = {json.dumps(service, sort_keys=True) for service in manifest["services"]}
        self.assertIn(json.dumps({"kind": "tcp", "port": 443}), services)
        self.assertIn(json.dumps({"kind": "unix", "path": "/private/var/run/mDNSResponder"}),
                      services)
        # The manifest validates with the queue's own protected set, the
        # maintenance-storage write excuse and the resolved Pi release slice.
        sandbox.validate_maintenance_manifest(
            manifest, runtime=self.store.root, protected=queue.protected_paths(task),
            maintenance_storage=queue.maintenance_storage_root,
            pi_release_root=plan["pi_release_root"])
        # Protected: the real ~/.pi, the global pi-memory dir, other projects'
        # maintenance stores, and the repository worktrees.
        protected = queue.protected_paths(task)
        self.assertIn(str(Path.home() / ".pi"), protected)
        self.assertIn(str(self.global_memory), protected)
        self.assertNotIn(store_dir, protected)

    # -- the credential -------------------------------------------------

    def test_the_key_reaches_only_the_child_environment(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 2)
        task = queue.enqueue(session["session_id"], through_seq=2)
        result = self.launch_with_fake_pi(queue, task_id=task["task_id"])
        self.assertEqual(result["state"], "done")
        # The fake key appears in NO record, event, mirror, artifact or file
        # the run wrote: grep the runtime and the attempt trees. (assertFalse
        # with a path-only message: an assertNotIn failure would print the
        # bytes it found.)
        for base in (self.store.root, queue.attempt_root):
            for path in sorted(base.rglob("*")):
                if path.is_file():
                    self.assertFalse(self.FAKE_KEY.encode() in path.read_bytes(),
                                     f"the key leaked into {path}")
        for row in self.store.db.execute("SELECT * FROM maintenance_tasks").fetchall():
            self.assertFalse(self.FAKE_KEY in json.dumps(row, default=str))
        mirror = (self.store.root / "context_events.jsonl").read_text()
        self.assertFalse(self.FAKE_KEY in mirror)

    # -- process control and outcomes -----------------------------------

    def test_run_bounded_kills_the_process_group_at_the_deadline(self):
        child = self.root / "sleep-child.py"
        child.write_text("import time\ntime.sleep(30)\n")
        outcome = maintenance.run_bounded(
            [sys.executable, "-B", str(child)], env=dict(os.environ), cwd=str(self.root),
            stdin_text="", stdout_path=self.root / "out.log", stderr_path=self.root / "err.log",
            deadline=0.5)
        self.assertTrue(outcome["killed"])
        self.assertIsNotNone(outcome["returncode"])
        # The child is really gone (killed and joined, not merely measured).
        with self.assertRaises(ProcessLookupError):
            os.kill(outcome["pid"], 0)

    def test_the_child_pid_and_identity_are_recorded_at_spawn(self):
        require_installed_pi(self)
        captured = {}
        executor = self.executor()

        def fake_bounded(argv, *, env, cwd, stdin_text, stdout_path, stderr_path,
                         deadline, on_spawn):
            captured["env"] = dict(env)
            captured["deadline"] = deadline
            on_spawn(4242, time.time())
            return {"returncode": 0, "killed": False,
                    "stdout": (Path(stdout_path)).read_text(), "stderr": ""}

        with mock.patch.object(executor, "run_bounded", side_effect=fake_bounded):
            queue = self.queue(executor=executor)
            session = self.enroll()
            self.seed_events(session["session_id"], 1)
            task = queue.enqueue(session["session_id"], through_seq=1)
            running = []

            original = queue._transition

            def watch(task_id, **updates):
                if updates.get("state") == "running":
                    running.append(dict(updates.get("worker_session") or {}))
                return original(task_id, **updates)

            with mock.patch.object(queue, "_transition", side_effect=watch):
                self.launch_with_fake_pi(queue, task_id=task["task_id"])
        env = captured["env"]
        self.assertEqual(env["AGENT_MANAGER_MAINTENANCE_TASK"], task["task_id"])
        self.assertIn("AGENT_MANAGER_MAINTENANCE_SOCKET", env)
        self.assertIn("AGENT_MANAGER_MAINTENANCE_TOKEN", env)
        self.assertEqual(env["ZAI_API_KEY"], self.FAKE_KEY)
        self.assertEqual(env["PI_MEMORY_DIR"],
                         str(queue.memory_store_dir(task).resolve()))
        self.assertTrue(env["PI_CODING_AGENT_DIR"].startswith(
            str(queue.attempt_root / task["task_id"])))
        self.assertEqual(env.get("PI_OFFLINE"), "1")
        self.assertNotIn("HARNESS_ZAI_KEY", env)   # the scoped name only

    def test_success_requires_exit_zero_and_a_report_and_records_usage(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = self.launch_with_fake_pi(queue, task_id=task["task_id"])
        self.assertEqual(result["state"], "done")
        record = queue.task(task["task_id"])
        self.assertIn("task_report", record["artifacts"])
        self.assertEqual(record["artifacts"]["usage"]["totalTokens"], 18)
        self.assertEqual(record["artifacts"]["export"]["files"]["events.jsonl"]["size"],
                         record["artifacts"]["export"]["files"]["events.jsonl"]["size"])

    def test_no_report_is_a_failure_even_when_pi_exits_zero(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        self.launch_with_fake_pi(queue, mode="noreport", task_id=task["task_id"])
        self.assertEqual(queue.task(task["task_id"])["state"], "failed")
        self.assertEqual(queue.task(task["task_id"])["error"]["kind"], "no_report")

    def test_quota_exhaustion_from_a_recorded_pi_error_holds(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = self.launch_with_fake_pi(queue, mode="quota", task_id=task["task_id"])
        self.assertEqual(result["state"], "held")
        error = queue.task(task["task_id"])["error"]
        self.assertEqual(error["kind"], "exhausted")
        self.assertTrue(error["reset_at"])

    def test_deadline_kill_is_transient_and_retried_once(self):
        require_installed_pi(self)
        self.launch_cfg.maintenance_deadline_seconds = 1
        self.launch_cfg.maintenance_transient_retries = 1
        queue = self.queue(executor=self.executor(), adapter=CountingAdapter())
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        sleeping = self.root / "sleep-child.py"
        sleeping.write_text("import time\ntime.sleep(30)\n")
        with mock.patch.object(maintenance.sandbox, "maintenance_command",
                               return_value=[sys.executable, "-B", str(sleeping)]):
            result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "failed")
        record = queue.task(task["task_id"])
        self.assertEqual(record["error"]["kind"], "deadline")
        self.assertEqual(record["attempt"], 2)


    def test_an_extension_load_failure_holds_needs_setup(self):
        # The live gate's measured failure: Pi exits on an extension that
        # cannot load — a deterministic setup problem, never transient.
        stderr = ('Error: Failed to load extension "/w/runtime/integration-bundles/d/pi-memory/'
                  'extensions/pi-memory/index.ts": Failed to load extension: fixture is not defined\n'
                  'Hint: Start without extensions using "pi -ne".\n')
        outcome = providers.maintenance_outcome("", stderr, 1, "glm-5.3")
        self.assertEqual(outcome["status"], "held", outcome)
        self.assertEqual(outcome["error"]["kind"], "needs_setup")
        self.assertIn("pi-memory/extensions/pi-memory/index.ts", outcome["error"]["missing"])
        self.assertIn("fixture is not defined", outcome["error"]["missing"])
        # A transport-shaped failure with no setup marker stays transient.
        transient = providers.maintenance_outcome("", "connection reset by peer", 1, "glm-5.3")
        self.assertEqual(transient["failure"]["kind"], "transient")

    def test_the_queue_holds_without_retry_when_pi_cannot_load_an_extension(self):
        require_installed_pi(self)
        queue = self.launch_queue()
        session = self.enroll()
        self.seed_events(session["session_id"], 1)
        task = queue.enqueue(session["session_id"], through_seq=1)
        result = self.launch_with_fake_pi(queue, mode="extfail", task_id=task["task_id"])
        self.assertEqual(result["state"], "held", result)
        record = queue.task(task["task_id"])
        self.assertEqual(record["attempt"], 1)  # a setup hold is never retried
        self.assertEqual(record["error"]["kind"], "needs_setup")
        self.assertIn("pi-memory/extensions/pi-memory/index.ts", record["error"]["missing"])

    def test_tls_read_roots_list_only_existing_realpath_dirs(self):
        roots = maintenance.tls_read_roots()
        for root in roots:
            self.assertTrue(Path(root).is_dir(), root)
            self.assertEqual(root, str(Path(root).resolve()))
        self.assertEqual(roots, sorted(set(roots)))
        # Only existing directories are listed, whatever the config names.
        with tempfile.TemporaryDirectory() as td:
            existing = Path(td) / "openssl"
            existing.mkdir()
            with mock.patch.object(maintenance, "TLS_CONFIG_DIRS",
                                   (str(existing), str(Path(td) / "missing"))), \
                    mock.patch.object(maintenance, "TLS_CONFIG_GLOB", str(Path(td) / "openssl@*")):
                self.assertEqual(maintenance.tls_read_roots(), [os.path.realpath(existing)])
            # Every installed openssl@N config dir joins (node follows the
            # current OpenSSL major: openssl@4 after the 2026-11-09 upgrade).
            (Path(td) / "openssl@4").mkdir()
            with mock.patch.object(maintenance, "TLS_CONFIG_DIRS", (str(existing),)), \
                    mock.patch.object(maintenance, "TLS_CONFIG_GLOB", str(Path(td) / "openssl@*")):
                self.assertEqual(maintenance.tls_read_roots(),
                                 sorted([os.path.realpath(existing),
                                         os.path.realpath(Path(td) / "openssl@4")]))
        # On this machine the measured OpenSSL config dir exists and joins
        # the Pi manifest's runtime read roots.
        if Path("/opt/homebrew/etc/openssl@3").is_dir():
            require_installed_pi(self)
            self.assertIn(str(Path("/opt/homebrew/etc/openssl@3").resolve()), roots)
            queue = self.launch_queue()
            session = self.enroll(host_session_id="hs-tls")
            self.seed_events(session["session_id"], 1)
            task = queue.enqueue(session["session_id"], through_seq=1)
            manifest = queue.build_manifest(task)
            for root in roots:
                self.assertIn(root, manifest["runtime_read_roots"])


class LiveMaintenanceTests(MaintenanceWorld):
    """The one gated live round trip (spec): the REAL executor, the REAL
    configured integration sources (the user's actual Ponytail and pi-memory
    checkouts, exactly as a production maintenance task resolves them), the
    REAL user Pi auth.json (only its zai.key value, read by the controller
    and never printed), one short Z.ai call — over this world's own
    temporary runtime, store and scratch. Skipped unless
    AGENT_MANAGER_LIVE_MAINTENANCE=1 — the manager runs it on the outer
    host; the skip reason carries the OUTER-HOST-ONLY marker because the
    launch needs a real nested sandbox-exec profile too."""

    #: Where the production controller configuration lives on this machine
    #: (the released manager checkout first, then the dev one) — the profile
    #: whose integration_sources a real maintenance task resolves.
    REAL_PROFILES = ((Path.home() / 'Harness/harness-agent_manager/harness-released/manager'),
                     (Path.home() / 'Harness/harness-agent_manager/harness-dev/manager'))

    @classmethod
    def real_profile_config(cls):
        """The production Config (integration_sources and all), or None when
        no real profile is installed. Only a profile whose Ponytail and
        pi-memory sources really carry the native extension files qualifies
        — the same files `Integrations.maintenance_bundle` pins."""
        for profile in cls.REAL_PROFILES:
            config = profile / "config.json"
            try:
                if not config.is_file():
                    continue
                cfg = Config.load(config)
            except (OSError, ValueError):
                continue
            sources = cfg.integration_sources
            required = ((sources.get("ponytail"), ("pi-extension/index.js",
                                                    "hooks/ponytail-config.js",
                                                    "hooks/ponytail-instructions.js",
                                                    "skills/ponytail/SKILL.md")),
                        (sources.get("pi_memory"), ("extensions/pi-memory/index.ts",
                                                     "extensions/pi-memory/tools.json",
                                                     "bin/memory", "lib/memlib.py",
                                                     "lib/schema.sql", "prompts/inject.jinja2")))
            if all(root and all((Path(root) / name).is_file() for name in names)
                   for root, names in required):
                return cfg
        return None

    def test_real_profile_config_resolves_the_installed_sources(self):
        # The resolver a production task uses: the installed profile's real
        # Ponytail/pi-memory sources, complete enough to launch (no missing
        # native piece). Skips where no real profile is installed.
        cfg = self.real_profile_config()
        if cfg is None:
            self.skipTest("no real profile config.json installed under "
                          + ", ".join(str(profile) for profile in self.REAL_PROFILES))
        from agent_harness.maintenance import maintenance_launch_plan
        plan = maintenance_launch_plan(cfg, self.store.root)
        self.assertEqual(plan["missing"], [], plan["missing"])
        self.assertTrue(Path(plan["ponytail_extension"]).is_file())
        self.assertTrue(Path(plan["pi_memory_extension"]).is_file())
        for extension in (plan["ponytail_extension"], plan["pi_memory_extension"]):
            # The launch pins bundle copies, never the source checkouts.
            self.assertIn("integration-bundles", extension)

    def test_live_maintenance_task_round_trip(self):
        if os.environ.get("AGENT_MANAGER_LIVE_MAINTENANCE") != "1":
            self.skipTest("OUTER-HOST-ONLY: live maintenance round trip gated by "
                          "AGENT_MANAGER_LIVE_MAINTENANCE=1 (spends one short "
                          "Z.ai call; also needs a real nested sandbox-exec profile)")
        from agent_harness.maintenance import PiMaintenanceExecutor
        cfg = self.real_profile_config()
        if cfg is None:
            self.skipTest("the live gate needs the real profile's Ponytail and "
                          "pi-memory sources (no qualifying config.json under "
                          + ", ".join(str(profile) for profile in self.REAL_PROFILES) + ")")
        self.canary_dir = self.root / "canary-space"
        self.canary_dir.mkdir(exist_ok=True)
        # This world's own scratch/runtime/store; the real profile's sources.
        cfg.scratch_dir = str(self.scratch)
        cfg.maintenance_deadline_seconds = 300
        cfg.maintenance_transient_retries = 1
        executor = PiMaintenanceExecutor(cfg, self.store,
                                         canary_dir=self.canary_dir)  # the real auth.json
        key = executor.zai_key()
        self.assertTrue(key, "the live gate needs a zai key in the user's Pi auth.json")
        self.assertEqual(executor.launch_plan()["missing"], [])
        queue = MaintenanceQueue(cfg, self.store, executor=executor,
                                 bridge_dir=str(self.bridges))
        session = self.enroll()
        self.seed_events(session["session_id"], 3)
        task = queue.enqueue(session["session_id"], through_seq=3)
        result = queue.run(task["task_id"])
        self.assertEqual(result["state"], "done", result)
        record = queue.task(task["task_id"])
        self.assertIn("task_report", record["artifacts"])
        # Task 3c: claude-mem manages the memory itself when its worker is
        # healthy on the outer host, else the backend is honestly unavailable.
        self.assertIn(record["notes_sync"], ("managed_by_claude_mem", "unavailable"))
        self.assertIn("usage", record["artifacts"])
        # The key is absent from every file the run wrote (never print it:
        # assertFalse with a path-only message).
        for base in (self.store.root, queue.attempt_root):
            for path in sorted(base.rglob("*")):
                if path.is_file():
                    self.assertFalse(key.encode() in path.read_bytes(),
                                     f"the key leaked into {path}")


if __name__ == "__main__":
    unittest.main()
