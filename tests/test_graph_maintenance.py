"""Stage 5 Task 7a: a Graphify refresh for every accepted stage.

Every accepted stage gets a maintenance task (``requested_outputs:
["graph"]``) holding an immutable export of the accepted snapshot, taken
under the brief repository lock and released before any build. The queue's
controller-side helper executor calls the new ``GraphStore.prepare_export``
— the export-consuming half of ``prepare`` (content identity, reuse, build,
validation, atomic publication) — with the real Graphify extraction running
under ``sandbox.maintenance_command``'s ``component: "helper"`` profile
(read: the task's export plus the interpreter's runtime roots; write: the
build's staging/temp/cache only; services: none). A host that cannot enforce
the profile holds the refresh with ``needs_setup`` — never a fallback to an
unsandboxed build.

The deterministic unit tests fake the extractor (the stage-2 store pattern);
only the outer-host-only class runs real Graphify and real sandbox-exec
(tests/host_only.py, AM-010): the manager executes those on the outer host.
Nothing here touches claude-mem data: the adapter is unavailable or a fake,
the memory port is pinned closed at the world level.
"""
import contextlib
import hashlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only
from test_claude_mem import pin_closed_port
from test_graph_query import FAKE_TOOLCHAIN, fake_graph, write_fake_build
from test_maintenance import FakeExecutor, ask
from test_worker import STAGE, FolderTestCase, git

from agent_harness import cli, graph, maintenance, sandbox
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.context import ContextStore
from agent_harness.engine import Engine
from agent_harness.folder import Folder
from agent_harness.graph import GraphStore, GraphifySettings, repository_identity
from agent_harness.graph_adapter import DEFAULT_GRAPHIFY_PYTHON, ExtractionError
from agent_harness.maintenance import MaintenanceBridge, MaintenanceQueue, UnavailableMemoryAdapter
from agent_harness.store import Store

GRAPHIFY_PYTHON = os.environ.get("AGENT_HARNESS_GRAPHIFY_PYTHON", DEFAULT_GRAPHIFY_PYTHON)
GRAPHIFY_PYTHON = os.path.expanduser(GRAPHIFY_PYTHON)
HAVE_GRAPHIFY = Path(GRAPHIFY_PYTHON).exists()

CORE_PY = '''"""Core helpers."""

def helper(value):
    return value * 2


def uses_helper(x):
    return helper(x) + 1
'''

CLI_PY = '''from lib.core import helper


def main():
    print(helper(2))
'''

#: The export record's required keys (the controller-validated contract).
RECORD_KEYS = {"repository_id", "scope", "snapshot", "tree", "export_path", "manifest"}


def add_code(repo):
    """A small committed code corpus on top of FolderTestCase's README."""
    (repo / "lib").mkdir(exist_ok=True)
    (repo / "lib" / "core.py").write_text(CORE_PY, encoding="utf-8")
    (repo / "tools").mkdir(exist_ok=True)
    (repo / "tools" / "cli.py").write_text(CLI_PY, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "code")


class FakeBuilds:
    """The stage-2 fake extractor: records what it saw, can fail on demand."""

    def __init__(self):
        self.calls = []
        self.error = None

    def __call__(self, source, out_dir):
        self.calls.append(sorted(path.relative_to(source).as_posix()
                                 for path in Path(source).rglob("*") if path.is_file()))
        if self.error is not None:
            out = Path(out_dir) / "graphify-out"
            out.mkdir(parents=True, exist_ok=True)
            (out / "graph.json").write_text('{"nodes": []}', encoding="utf-8")
            raise self.error
        return write_fake_build(fake_graph(source), out_dir)


class GraphRefreshWorld(FolderTestCase):
    """A repository with code, a controller runtime and the maintenance/graph pair."""

    def setUp(self):
        super().setUp()
        add_code(self.repo)
        self.store = Store(self.root / "runtime")
        self.contexts = ContextStore(self.store)
        pin_closed_port(self)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self._bridge_world = tempfile.TemporaryDirectory(prefix="gmt")
        self.addCleanup(self._bridge_world.cleanup)
        self.bridges = Path(self._bridge_world.name)
        self.cfg = Config(profile="manager", scratch_dir=str(self.scratch),
                          maintenance_deadline_seconds=300,
                          maintenance_transient_retries=0)
        self.builds = FakeBuilds()

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def settings(self):
        return GraphifySettings(enabled=True, python=str(sys.executable))

    def graph_store(self, **kwargs):
        options = {"toolchain": dict(FAKE_TOOLCHAIN), "builder": self.builds, **kwargs}
        return GraphStore(self.store.root, self.settings(), **options)

    def queue(self, **overrides):
        overrides.setdefault("graph_store_factory", lambda task: self.graph_store())
        return MaintenanceQueue(self.cfg, self.store, executor=FakeExecutor(),
                                adapter=UnavailableMemoryAdapter(),
                                bridge_dir=str(self.bridges), **overrides)

    def enroll(self, worktree=None, host_session_id="hs-1"):
        folder = Folder(worktree or self.repo)
        identity = {"host": "claude", "host_session_id": host_session_id,
                    "repository_id": repository_identity(folder),
                    "worktree": str(folder.root), "branch": "main",
                    "head": git(folder.root, "rev-parse", "HEAD"),
                    "profile_hash": "p" * 16, "job_id": None, "owner_generation": 0}
        return self.contexts.open_session(identity)

    def accept_stage(self, stage_id="job-1:1", commit=None, session_id=None, queue=None,
                     worktree=None):
        """Enqueue one accepted stage's refresh, the way acceptance does."""
        session_id = session_id or self.enroll(worktree=worktree)["session_id"]
        if not self.contexts.event_stats(session_id).get("last_seq"):
            self.contexts.append_event(session_id, {"kind": "worker_call_started",
                                                    "event_id": f"evt-{uuid.uuid4().hex[:12]}",
                                                    "payload": {}})
        commit = commit or git(worktree or self.repo, "rev-parse", "HEAD")
        last = self.contexts.event_stats(session_id)["last_seq"]
        return (queue or self.queue()).enqueue_stage(session_id, stage_id, commit, last)

    def run_task(self, task):
        return (self.queue() if isinstance(task, str) else self.queue()).run(
            task if isinstance(task, str) else task["task_id"])


class SharedRetryabilityTests(GraphRefreshWorld):
    """7b review carry-over: the retention plan and the queue compute export
    retryability through ONE shared predicate, not two copies that can drift."""

    def insert_task(self, task_id, state, attempt, *, settled=True):
        record = {"schema_version": 1, "task_id": task_id, "session_id": "s1",
                  "repository_id": "r-fixture",
                  "source_range": {"from_seq": 1, "through_seq": 1},
                  "accepted_snapshot": "c1", "requested_outputs": ["graph"],
                  "access_manifest_hash": None, "state": state, "attempt": attempt,
                  "worker_session": None,
                  "artifacts": {"stage": {"stage_id": "job-1:1"},
                                **({"graph": {"state": "ready", "graph_id": "g-one"}}
                                   if settled else {})},
                  "error": None, "worktree": "/w1", "project_id": "p1",
                  "profile_digest": None, "notes_sync": None,
                  "created_at": 1.0, "updated_at": 1.0}
        with self.store.db:
            self.store.db.execute(
                f"INSERT INTO maintenance_tasks ({','.join(maintenance.TASK_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(maintenance.TASK_COLUMNS))})",
                [json.dumps(record[column]) if column in maintenance.TASK_JSON_FIELDS
                 and record[column] is not None else record[column]
                 for column in maintenance.TASK_COLUMNS])
        return record

    def test_retention_and_the_queue_share_one_retryability_predicate(self):
        held = {"task_id": "t", "state": maintenance.HELD, "attempt": 5}
        retryable = {"task_id": "t", "state": maintenance.FAILED, "attempt": 1}
        exhausted = {"task_id": "t", "state": maintenance.FAILED, "attempt": 2}
        done = {"task_id": "t", "state": maintenance.DONE, "attempt": 0}
        self.assertEqual([maintenance.task_export_retryable(task, 1)
                          for task in (held, retryable, exhausted, done)],
                         [True, True, False, False])
        queue = self.queue()
        for task in (held, retryable, exhausted, done):
            self.assertEqual(maintenance.task_export_retryable(task, queue.transient_retries),
                             queue._task_export_retryable(task))

    def test_stage_export_retention_routes_through_the_shared_predicate(self):
        self.cfg.maintenance_transient_retries = 0
        self.insert_task("mt-exhausted", maintenance.FAILED, 9)  # beyond any budget
        facts = maintenance.stage_export_retention(self.cfg, self.store)
        self.assertEqual(facts["mt-exhausted"],
                         {"state": "failed", "protected": False})
        with mock.patch.object(maintenance, "task_export_retryable", return_value=True):
            stubbed = maintenance.stage_export_retention(self.cfg, self.store)
        self.assertTrue(stubbed["mt-exhausted"]["protected"])  # the shared name answered


class EnqueueStageTests(GraphRefreshWorld):
    def test_unknown_session_and_bad_arguments_are_refused(self):
        queue = self.queue()
        with self.assertRaises(ValueError):
            queue.enqueue_stage("nope", "job-1:1", "a" * 40, 1)
        session = self.enroll()
        self.contexts.append_event(session["session_id"],
                                   {"kind": "worker_call_started", "event_id": "e1",
                                    "payload": {}})
        sid, head = session["session_id"], git(self.repo, "rev-parse", "HEAD")
        for args in (("", head, 1), ("job-1:1", "", 1), ("job-1:1", head, 0),
                     ("job-1:1", head, 2), ("job-1:1", "deadbeef", 1)):
            with self.assertRaises(ValueError, msg=repr(args)):
                queue.enqueue_stage(sid, *args)
        self.assertEqual(queue.tasks(), [])

    def test_stage_task_holds_an_immutable_export_and_record(self):
        head = git(self.repo, "rev-parse", "HEAD")
        task = self.accept_stage("job-1:1", commit=head)
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["requested_outputs"], ["graph"])
        self.assertEqual(task["accepted_snapshot"], head)
        self.assertEqual((task["artifacts"].get("stage") or {}).get("stage_id"), "job-1:1")
        export = Path(task["artifacts"]["export"]["path"])
        self.assertEqual(export, self.store.root / "graphs" / ".staging" / "exports"
                         / task["task_id"])
        self.assertTrue(export.is_dir())
        # Immutable export: regular read-only files, no symlinks.
        self.assertEqual(stat.S_IMODE(export.stat().st_mode), 0o555)
        for path in sorted(export.rglob("*")):
            self.assertFalse(path.is_symlink(), path)
            if path.is_file():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o444)
        record = task["artifacts"]["export"]["record"]
        self.assertEqual(set(record) & RECORD_KEYS, RECORD_KEYS)
        self.assertEqual(record["snapshot"], head)
        self.assertEqual(record["scope"], ".")
        manifest = record["manifest"]
        self.assertIn("lib/core.py", manifest)
        content = (export / "lib" / "core.py").read_bytes()
        self.assertEqual(manifest["lib/core.py"],
                         hashlib.sha256(content).hexdigest())
        # The recorded file digests agree with the export manifest.
        files = task["artifacts"]["export"]["files"]
        self.assertEqual(files["lib/core.py"]["sha256"], manifest["lib/core.py"])

    def test_duplicate_stage_snapshot_is_deduplicated(self):
        head = git(self.repo, "rev-parse", "HEAD")
        queue = self.queue()
        first_session = self.enroll()
        self.contexts.append_event(first_session["session_id"],
                                   {"kind": "worker_call_started", "event_id": "e1",
                                    "payload": {}})
        first = queue.enqueue_stage(first_session["session_id"], "job-1:1", head, 1)
        again_session = self.enroll(host_session_id="hs-2")
        self.contexts.append_event(again_session["session_id"],
                                   {"kind": "worker_call_started",
                                    "event_id": "evt-dedup-2", "payload": {}})
        again = queue.enqueue_stage(again_session["session_id"], "job-1:1", head, 1)
        self.assertEqual(again["task_id"], first["task_id"])
        self.assertTrue(again["deduplicated"])
        # A different snapshot of the same stage is a new refresh.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "drift")
        later = git(self.repo, "rev-parse", "HEAD")
        third = self.accept_stage("job-1:1", commit=later, queue=queue)
        self.assertNotEqual(third["task_id"], first["task_id"])
        self.assertFalse(third.get("deduplicated"))
        self.assertEqual(len(queue.tasks()), 2)

    def test_a_busy_repository_is_reported_never_raised(self):
        fd = Folder(self.repo).lock(self.store.root / "locks", "worker-call-1")
        try:
            result = self.accept_stage()
        finally:
            os.close(fd)
        self.assertEqual(result["status"], "folder_busy")
        self.assertEqual(result["holder"]["holder"], "worker-call-1")
        self.assertEqual(self.queue().tasks(), [])


class RefreshRunTests(GraphRefreshWorld):
    def accepted_graph(self, task_id):
        return (self.queue().task(task_id)["artifacts"] or {}).get("graph")

    def test_every_accepted_stage_gets_a_refresh_record(self):
        first = self.accept_stage("job-1:1")
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# two\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "stage two")
        second = self.accept_stage("job-1:2")
        queue = self.queue()
        outcomes = [queue.run(first["task_id"]), queue.run(second["task_id"])]
        self.assertEqual([outcome["state"] for outcome in outcomes], ["done", "done"])
        records = [self.accepted_graph(first["task_id"]),
                   self.accepted_graph(second["task_id"])]
        self.assertEqual([record["state"] for record in records], ["ready", "ready"])
        self.assertIn("graph_id", records[0])
        self.assertIn("graph_id", records[1])
        self.assertNotEqual(records[0]["graph_id"], records[1]["graph_id"])
        for task_id in (first["task_id"], second["task_id"]):
            artifact = Path(self.accepted_graph(task_id)["artifact"])
            self.assertTrue((artifact / "manifest.json").is_file())

    def test_doc_only_stage_reuses_code_graph(self):
        first = self.accept_stage("job-1:1")
        (self.repo / "README.md").write_text("Docs only\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "docs")
        second = self.accept_stage("job-1:2")
        queue = self.queue()
        queue.run(first["task_id"])
        queue.run(second["task_id"])
        records = [self.accepted_graph(first["task_id"]),
                   self.accepted_graph(second["task_id"])]
        self.assertEqual(records[0]["state"], "ready")
        self.assertEqual(records[1]["state"], "reused")
        self.assertFalse(records[0]["reused"])
        self.assertTrue(records[1]["reused"])
        self.assertEqual(records[0]["graph_id"], records[1]["graph_id"])
        self.assertEqual(len(self.builds.calls), 1)  # one extraction, one graph

    def test_newer_checkout_does_not_change_accepted_graph(self):
        task = self.accept_stage("job-1:1")
        queue = self.queue()
        queue.run(task["task_id"])
        original = self.accepted_graph(task["task_id"])
        # The checkout moves ahead after acceptance.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# later\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "later work")
        # The accepted stage's refresh still describes its own snapshot.
        record = queue.refresh_graph(task["task_id"])
        self.assertEqual(record["graph_id"], original["graph_id"])
        self.assertTrue(record["reused"])
        self.assertEqual(record["snapshot"], task["accepted_snapshot"])
        manifest = json.loads((Path(record["artifact"]) / "manifest.json").read_text())
        self.assertEqual(manifest["binding"]["snapshot"], task["accepted_snapshot"])

    def test_failed_refresh_cannot_be_marked_current(self):
        task = self.accept_stage("job-1:1")
        self.builds.error = ExtractionError("graphify extract failed (exit 1): boom")
        outcome = self.run_task(task)
        self.assertEqual(outcome["state"], "failed")
        self.assertEqual(outcome["error"]["kind"], "build_failed")
        record = self.accepted_graph(task["task_id"])
        self.assertEqual(record["state"], "failed")
        self.assertNotIn("graph_id", record)
        self.assertEqual(self.queue().graph_refresh_record(task["task_id"]), record)
        # A failure-shaped result may never carry a graph id onto the record.
        with self.assertRaises(ValueError):
            self.queue()._record_graph_refresh(task["task_id"],
                                               {"status": "build_failed",
                                                "graph_id": "g-forged"})
        self.assertEqual(self.accepted_graph(task["task_id"]).get("graph_id"), None)

    def test_held_refresh_never_falls_back_to_an_unsandboxed_build(self):
        task = self.accept_stage("job-1:1")
        self.builds.error = sandbox.BoundaryError(
            "the sandbox probe could not run: nested Seatbelt")
        outcome = self.run_task(task)
        self.assertEqual(outcome["state"], "held")
        self.assertEqual(outcome["error"]["kind"], "needs_setup")
        self.assertIn("sandbox", outcome["error"]["missing"])
        record = self.accepted_graph(task["task_id"])
        self.assertEqual(record["state"], "held")
        self.assertNotIn("graph_id", record)

    def test_build_completes_while_the_coding_lock_is_held(self):
        task = self.accept_stage("job-1:1")
        # A coding worker holds the repository lock throughout the build.
        fd = Folder(self.repo).lock(self.store.root / "locks", "worker-call-9")
        try:
            outcome = self.run_task(task)
        finally:
            os.close(fd)
        self.assertEqual(outcome["state"], "done")
        self.assertEqual(self.accepted_graph(task["task_id"])["state"], "ready")

    def test_renamed_and_deleted_files_change_identity(self):
        first = self.accept_stage("job-1:1")
        (self.repo / "lib" / "extra.py").write_text("extra = 1\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "add")
        added = self.accept_stage("job-1:2")
        (self.repo / "lib" / "extra.py").unlink()
        (self.repo / "tools" / "cli.py").rename(self.repo / "tools" / "main.py")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "rename and delete")
        renamed = self.accept_stage("job-1:3")
        queue = self.queue()
        for task in (first, added, renamed):
            self.assertEqual(queue.run(task["task_id"])["state"], "done")
        graphs = [self.accepted_graph(task["task_id"]) for task in (first, added, renamed)]
        self.assertEqual(len({g["graph_id"] for g in graphs}), 3)
        manifest = json.loads((Path(graphs[2]["artifact"]) / "manifest.json").read_text())
        sources = [path for path, _ in manifest["inputs"]["files"]]
        self.assertIn("tools/main.py", sources)
        self.assertNotIn("tools/cli.py", sources)
        self.assertNotIn("lib/extra.py", sources)

    def test_two_worktrees_refresh_their_own_exports(self):
        second = self.root / "wt2"
        git(self.repo, "worktree", "add", "-b", "wt2", str(second))
        first_task = self.accept_stage("job-1:1")
        second_session = self.enroll(worktree=second, host_session_id="hs-2")
        second_task = self.accept_stage("job-1:1", worktree=second,
                                        session_id=second_session["session_id"])
        self.assertNotEqual(first_task["task_id"], second_task["task_id"])
        self.assertNotEqual(first_task["worktree"], second_task["worktree"])
        queue = self.queue()
        for task in (first_task, second_task):
            self.assertEqual(queue.run(task["task_id"])["state"], "done")
        graphs = [self.accepted_graph(task["task_id"]) for task in (first_task, second_task)]
        # Identical corpora of one repository: one published graph, two records.
        self.assertEqual(graphs[0]["graph_id"], graphs[1]["graph_id"])
        self.assertEqual([state for state in (graphs[0]["state"], graphs[1]["state"])],
                         ["ready", "reused"])

    def test_refresh_graph_records_without_driving_the_task(self):
        task = self.accept_stage("job-1:1")
        record = self.queue().refresh_graph(task["task_id"])
        self.assertEqual(record["state"], "ready")
        self.assertEqual(self.queue().task(task["task_id"])["state"], "queued")

    def test_run_refuses_unknown_tasks(self):
        with self.assertRaises(ValueError):
            self.queue().run("mt-nope")


class PrepareExportTests(GraphRefreshWorld):
    """The export-consuming half of prepare, driven directly."""

    def stage_record(self, **overrides):
        task = self.accept_stage()
        record = dict(task["artifacts"]["export"]["record"])
        record.update(overrides)
        return task, record

    def test_record_shape_is_validated(self):
        task, record = self.stage_record()
        store = self.graph_store()
        self.assertEqual(store.prepare_export(record)["status"], "ready")
        _, broken = self.stage_record()
        for key in RECORD_KEYS:
            damaged = {k: v for k, v in broken.items() if k != key}
            self.assertEqual(store.prepare_export(damaged)["status"], "invalid_export",
                             msg=f"missing {key}")
        _, broken = self.stage_record()
        broken["surprise"] = 1
        self.assertEqual(store.prepare_export(broken)["status"], "invalid_export")
        for field, value in (("scope", "/etc"), ("scope", "../up"),
                             ("export_path", str(self.root / "elsewhere")),
                             ("manifest", {"lib/core.py": "not-hex"})):
            _, damaged = self.stage_record()
            damaged[field] = value
            self.assertEqual(store.prepare_export(damaged)["status"], "invalid_export",
                             msg=f"{field}={value!r}")
        self.assertEqual(len(self.builds.calls), 1)  # one real build only

    def test_export_must_match_its_manifest(self):
        task, record = self.stage_record()
        export = Path(record["export_path"])
        store = self.graph_store()
        os.chmod(export, 0o755)
        os.chmod(export / "lib", 0o755)
        (export / "lib" / "planted.py").write_text("x = 1\n", encoding="utf-8")
        os.chmod(export, 0o555)
        self.assertEqual(store.prepare_export(record)["status"], "invalid_export")
        os.chmod(export, 0o755)
        (export / "lib" / "planted.py").unlink()
        os.chmod(export / "lib", 0o755)
        os.chmod(export / "lib" / "core.py", 0o644)
        (export / "lib" / "core.py").write_text("tampered = True\n", encoding="utf-8")
        os.chmod(export, 0o555)
        self.assertEqual(store.prepare_export(record)["status"], "invalid_export")

    def test_symlink_pointing_outside_the_export_is_rejected(self):
        task, record = self.stage_record()
        export = Path(record["export_path"])
        store = self.graph_store()
        canary = self.root / "outside-secret.txt"
        canary.write_text("secret\n", encoding="utf-8")
        os.chmod(export, 0o755)
        os.chmod(export / "lib", 0o755)
        os.symlink(canary, export / "lib" / "escape")
        os.chmod(export, 0o555)
        result = store.prepare_export(record)
        self.assertEqual(result["status"], "invalid_export")
        self.assertIn("escape", result["reason"])
        # A symlink staying inside the export is not a rejection.
        os.chmod(export, 0o755)
        (export / "lib" / "escape").unlink()
        os.symlink("../tools/cli.py", export / "lib" / "inside")
        os.chmod(export, 0o555)
        self.assertEqual(store.prepare_export(record)["status"], "ready")

    def test_prepared_export_reuses_the_published_artifact(self):
        task, record = self.stage_record()
        store = self.graph_store()
        first = store.prepare_export(record)
        self.assertEqual(first["status"], "ready")
        self.assertFalse(first["reused"])
        second = self.graph_store().prepare_export(record)
        self.assertEqual(second["status"], "ready")
        self.assertTrue(second["reused"])
        self.assertEqual(second["graph_id"], first["graph_id"])
        self.assertEqual(len(self.builds.calls), 1)


class BridgeGraphRefreshTests(GraphRefreshWorld):
    def poll_refresh(self, bridge, task_id, timeout=15.0):
        """Poll ``graph.refresh_status`` until the background refresh lands."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = ask(bridge, {"token": bridge.token, "task_id": task_id,
                                "op": "graph.refresh_status", "args": {}})
            if last["status"] != "pending":
                return last
            time.sleep(0.05)
        self.fail(f"the background graph refresh never landed: {last!r}")

    def refresh_response(self, bridge, task_id, **args):
        return ask(bridge, {"token": bridge.token, "task_id": task_id,
                            "op": "graph.refresh", "args": args})

    def test_graph_refresh_serves_only_the_bound_task(self):
        task = self.accept_stage("job-1:1")
        queue = self.queue()
        bridge = MaintenanceBridge(queue, task["task_id"], UnavailableMemoryAdapter(),
                                   base_dir=str(self.bridges))
        bridge.open()
        self.addCleanup(bridge.close)
        # The status op is idle before anything asked for a refresh.
        self.assertEqual(ask(bridge, {"token": bridge.token, "task_id": task["task_id"],
                                      "op": "graph.refresh_status", "args": {}}),
                         {"status": "idle"})
        # The op answers pending immediately: the build runs OFF the serving
        # thread (Task 7b); the status op reports the recorded result.
        response = self.refresh_response(bridge, task["task_id"])
        self.assertEqual(response["status"], "pending", response)
        self.assertEqual(response["follow_up"], "graph.refresh_status")
        refresh = self.poll_refresh(bridge, task["task_id"])
        self.assertEqual(refresh["status"], "ok", refresh)
        self.assertEqual(refresh["refresh"]["state"], "ready")
        graph_id = refresh["refresh"]["graph_id"]
        # Idempotent by design (documented at MaintenanceBridge.OPS): a
        # repeat needs no mutation_id and answers the completed refresh.
        repeat = self.refresh_response(bridge, task["task_id"])
        self.assertEqual(repeat["status"], "ok", repeat)
        self.assertEqual(repeat["refresh"]["state"], "ready")
        self.assertEqual(repeat["refresh"]["graph_id"], graph_id)
        self.assertNotIn("mutation_id", response)  # never required, never consumed
        # No path argument: the export is bound to the task, never chosen.
        self.assertEqual(self.refresh_response(bridge, task["task_id"],
                                               path="/etc/passwd")["status"],
                         "bad_request")
        response = ask(bridge, {"token": bridge.token, "task_id": "mt-other",
                                "op": "graph.refresh", "args": {}})
        self.assertEqual(response["status"], "denied")

    def test_graph_refresh_does_not_block_other_bridge_ops(self):
        """Task 7b: a whole build must never block the bridge's single
        serving thread — other ops answer while the refresh runs."""
        task = self.accept_stage("job-1:1")
        graphs = self.graph_store()
        original = graphs.prepare_export
        started, release = threading.Event(), threading.Event()

        def blocking_prepare(record):
            started.set()
            self.assertTrue(release.wait(20), "the refresh never ran")
            return original(record)

        graphs.prepare_export = blocking_prepare
        queue = self.queue(**{"graph_store_factory": lambda task_record: graphs})
        bridge = MaintenanceBridge(queue, task["task_id"], UnavailableMemoryAdapter(),
                                   base_dir=str(self.bridges))
        bridge.open()
        self.addCleanup(bridge.close)
        self.assertEqual(self.refresh_response(bridge, task["task_id"])["status"],
                         "pending")
        self.assertTrue(started.wait(20), "the refresh never started")
        # While the build is still blocked, the serving thread answers.
        response = ask(bridge, {"token": bridge.token, "task_id": task["task_id"],
                                "op": "export.list", "args": {}})
        self.assertEqual(response["status"], "ok", response)
        status = ask(bridge, {"token": bridge.token, "task_id": task["task_id"],
                              "op": "graph.refresh_status", "args": {}})
        self.assertEqual(status["status"], "pending", status)
        release.set()
        refresh = self.poll_refresh(bridge, task["task_id"])
        self.assertEqual(refresh["status"], "ok", refresh)
        self.assertEqual(refresh["refresh"]["state"], "ready")
        # The op recorded without driving the task state machine.
        self.assertEqual(self.queue().task(task["task_id"])["state"], "queued")


class StatusTests(GraphRefreshWorld):
    def test_status_shows_per_stage_refresh_state(self):
        task = self.accept_stage("job-1:1")
        self.run_task(task)
        report = maintenance.maintenance_status(self.store)
        entry = next(item for item in report["tasks"]
                     if item["task_id"] == task["task_id"])
        self.assertEqual(entry["stage_id"], "job-1:1")
        self.assertEqual(entry["graph"]["state"], "ready")
        self.assertIn("graph_id", entry["graph"])
        text = maintenance.format_status(report)
        self.assertIn(task["task_id"], text)
        self.assertIn("job-1:1", text)
        self.assertIn("ready", text)
        # A failed refresh shows its state without a graph id.
        self.builds.error = ExtractionError("boom")
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# two\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "two")
        failed = self.accept_stage("job-1:2")
        self.run_task(failed)
        entry = next(item for item in maintenance.maintenance_status(self.store)["tasks"]
                     if item["task_id"] == failed["task_id"])
        self.assertEqual(entry["graph"]["state"], "failed")
        self.assertNotIn("graph_id", entry["graph"])
        self.assertIn("failed", maintenance.format_status(
            maintenance.maintenance_status(self.store)))


class EngineAcceptanceTests(GraphRefreshWorld):
    def accepted_job(self, engine):
        base = Folder(self.repo).snapshot(None, "test base", self.scratch)
        job = {"id": "job-1", "status": "running", "folder": str(self.repo),
               "repository": str(self.repo), "stages": [dict(STAGE)], "stage_index": 0,
               "report": "r", "review": {"handoff": "h", "verdict": "approve"},
               "worker_calls": [], "stage_base": base, "reviewed": base,
               "phase": "accept", "answered_by": None}
        self.assertTrue(engine.accept(job))
        return job, base

    def test_headless_acceptance_enqueues_the_stage_refresh(self):
        self.cfg.graphify = {"enabled": True, "python": str(sys.executable)}
        session = self.enroll()
        engine = Engine(self.cfg, self.store, None,
                        types.SimpleNamespace(graph_refs=lambda ids: []),
                        maintenance=self.queue())
        job, base = self.accepted_job(engine)
        tasks = self.queue().tasks()
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task["requested_outputs"], ["graph"])
        self.assertEqual(task["accepted_snapshot"], base)
        self.assertEqual(task["artifacts"]["stage"]["stage_id"], "job-1:1")
        self.assertEqual(task["session_id"], session["session_id"])
        kinds = [event["kind"] for event in
                 self.contexts.events_after(session["session_id"], 0, 50)]
        self.assertIn("stage_accepted", kinds)
        self.assertIn("maintenance_task", kinds)

    def test_acceptance_without_a_session_or_graph_enqueues_nothing(self):
        # No enrolled session: nothing to refresh.
        engine = Engine(self.cfg, self.store, None,
                        types.SimpleNamespace(graph_refs=lambda ids: []),
                        maintenance=self.queue())
        self.accepted_job(engine)
        self.assertEqual(self.queue().tasks(), [])
        # Graphify disabled: no refresh even with a session.
        session = self.enroll(host_session_id="hs-2")
        engine = Engine(self.cfg, self.store, None,
                        types.SimpleNamespace(graph_refs=lambda ids: []),
                        maintenance=self.queue())
        self.accepted_job(engine)
        self.assertEqual(self.queue().tasks(), [])
        self.assertEqual(self.contexts.event_stats(session["session_id"])["events"], 1)


class InteractiveCliTests(GraphRefreshWorld):
    def setUp(self):
        super().setUp()
        self.home = self.root / "cli-home"
        self.home.mkdir()
        self.cfg.graphify = {"enabled": True, "python": str(sys.executable)}
        self.cfg.save(self.home / "config.json")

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
                    import gc
                    gc.collect()
        return code, out.getvalue(), err.getvalue()

    def cli_world(self):
        self.store.db.close()
        store = Store(self.home / ".runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        folder = Folder(self.repo)
        identity = {"host": "claude", "host_session_id": "hs-1",
                    "repository_id": repository_identity(folder),
                    "worktree": str(folder.root), "branch": "main",
                    "head": git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"],
                              {"kind": "worker_call_started", "event_id": "e1",
                               "payload": {}})
        return store, contexts, session

    def test_interactive_accept_records_the_event_and_enqueues(self):
        store, contexts, session = self.cli_world()
        head = git(self.repo, "rev-parse", "HEAD")
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1")
        self.assertEqual((code, err), (0, ""), err)
        payload = json.loads(out)
        self.assertIn("task_id", payload)
        task = maintenance.MaintenanceQueue(
            self.cfg, store, bridge_dir=str(self.bridges)).task(payload["task_id"])
        self.assertIsNotNone(task)
        self.assertEqual(task["accepted_snapshot"], head)  # --commit HEAD default
        self.assertEqual(task["artifacts"]["stage"]["stage_id"], "job-9:1")
        kinds = [event["kind"] for event in
                 contexts.events_after(session["session_id"], 0, 50)]
        self.assertIn("stage_accepted", kinds)
        accepted = next(event for event in
                        contexts.events_after(session["session_id"], 0, 50)
                        if event["kind"] == "stage_accepted")
        self.assertEqual(accepted["payload"]["stage"], "job-9:1")
        self.assertEqual(accepted["payload"]["commit"], head)

    def test_interactive_accept_refuses_an_unknown_commit(self):
        self.cli_world()
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1",
                                      "--commit", "deadbeef")
        self.assertEqual(code, 1)
        self.assertIn("unknown commit", err)
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1",
                                      "--commit", "HEAD~1")
        self.assertEqual(code, 0)
        task = json.loads(out)
        store = Store(self.home / ".runtime")
        self.addCleanup(store.db.close)
        record = maintenance.MaintenanceQueue(self.cfg, store).task(task["task_id"])
        self.assertEqual(record["accepted_snapshot"],
                         git(self.repo, "rev-parse", "HEAD~1"))

    # -- Task 8b: --review ties an acceptance to a review's reviewed tree --

    def record_review_call(self, call_id, report, role="task_review"):
        """A finished review call record in the runtime the CLI reads."""
        from agent_harness.worker import WorkerCalls
        call_dir = self.home / ".runtime" / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(self.repo), "repository": str(self.repo),
             "cwd": str(self.repo), "stage": {"title": "Review", "task": "review",
             "acceptance": "review", "role": role, "skills": []},
             "tools": [], "writable_paths": [], "base": "b" * 40,
             "created_at": time.time()}))
        WorkerCalls.write_status(call_dir, state="finished", created_at=time.time(),
                                 finished_at=time.time(), report=json.dumps(report))
        return call_id

    def ocr_review_report(self, tree, complete=True):
        return {"backend": "ocr", "model": "glm-5.3", "reviewed_base": "b" * 40,
                "reviewed_head": "h" * 40, "reviewed_tree": tree, "complete": complete,
                "coverage": {"complete": complete, "files": {}, "source": "summary counts",
                             "reason": None},
                "findings": [], "quality_verdict": "pass" if complete else "unknown",
                "artifacts": {}, "failure": None if complete else {"kind": "unknown_coverage",
                                                                    "message": "held"}}

    def test_accept_review_records_the_spec_acceptance_tied_to_the_tree(self):
        store, contexts, session = self.cli_world()
        head_tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        review = self.record_review_call("aaaabbbbcccc", self.ocr_review_report(head_tree))
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1",
                                      "--review", review)
        self.assertEqual((code, err), (0, ""), err)
        payload = json.loads(out)
        self.assertEqual(payload["review"], {"call": review, "backend": "ocr",
                                              "reviewed_tree": head_tree})
        self.assertEqual(payload["specification_acceptance"], "manager")
        accepted = next(event for event in
                        contexts.events_after(session["session_id"], 0, 50)
                        if event["kind"] == "stage_accepted")
        self.assertEqual(accepted["payload"]["review"]["reviewed_tree"], head_tree)
        self.assertEqual(accepted["payload"]["specification_acceptance"], "manager")

    def test_accept_review_refuses_a_mismatched_tree(self):
        self.cli_world()
        review = self.record_review_call("bbbbccccdddd", self.ocr_review_report("f" * 40))
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1",
                                      "--review", review)
        self.assertEqual(code, 1)
        self.assertIn("mismatched tree", err)
        self.assertIn("f" * 40, err)
        # nothing was recorded or enqueued
        self.assertEqual(maintenance.MaintenanceQueue(
            self.cfg, Store(self.home / ".runtime")).tasks(), [])

    def test_accept_review_refuses_an_incomplete_or_non_review_call(self):
        self.cli_world()
        held = self.record_review_call("ccccddddeeee",
                                       self.ocr_review_report("t" * 40, complete=False))
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1",
                                      "--review", held)
        self.assertEqual(code, 1)
        self.assertIn("incomplete", err)
        implementer = self.record_review_call("ddddeeeeffff",
                                              {"summary": "did", "complete": True,
                                               "status": "done", "checks": [], "risks": ""},
                                              role="implement")
        code, out, err = self.run_cli("interactive", "accept", "--stage", "job-9:1",
                                      "--review", implementer)
        self.assertEqual(code, 1)
        self.assertIn("not an ended review", err)


class MaintenanceRunCliTests(GraphRefreshWorld):
    def setUp(self):
        super().setUp()
        self.home = self.root / "cli-home"
        self.home.mkdir()
        self.cfg.graphify = {"enabled": True, "python": str(sys.executable)}
        self.cfg.save(self.home / "config.json")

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
                    import gc
                    gc.collect()
        return code, out.getvalue(), err.getvalue()

    def fake_cli_graphs(self):
        """Patch maintenance.GraphStore so the CLI's own queue builds through
        the fake extractor (the engine tests' established pattern)."""

        def factory(runtime, settings, **kwargs):
            options = dict(kwargs)
            options["toolchain"] = dict(FAKE_TOOLCHAIN)
            options["builder"] = self.builds
            return GraphStore(runtime, settings, **options)

        return mock.patch.object(maintenance, "GraphStore", factory)

    def test_maintenance_run_runs_queued_graph_tasks(self):
        self.store.db.close()
        store = Store(self.home / ".runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        folder = Folder(self.repo)
        identity = {"host": "claude", "host_session_id": "hs-1",
                    "repository_id": repository_identity(folder),
                    "worktree": str(folder.root), "branch": "main",
                    "head": git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"],
                              {"kind": "worker_call_started", "event_id": "e1",
                               "payload": {}})
        head = git(self.repo, "rev-parse", "HEAD")
        queue = MaintenanceQueue(self.cfg, store, executor=FakeExecutor(),
                                 adapter=UnavailableMemoryAdapter(),
                                 bridge_dir=str(self.bridges),
                                 graph_store_factory=lambda task: GraphStore(
                                     store.root, GraphifySettings(
                                         enabled=True, python=str(sys.executable)),
                                     toolchain=dict(FAKE_TOOLCHAIN), builder=self.builds))
        task = queue.enqueue_stage(session["session_id"], "job-1:1", head, 1)
        with self.fake_cli_graphs():
            code, out, err = self.run_cli("maintenance", "run", "--json")
        self.assertEqual((code, err), (0, ""), err)
        report = json.loads(out)
        self.assertEqual(report["results"][0]["state"], "done")
        self.assertEqual(queue.task(task["task_id"])["state"], "done")
        # A second run has nothing queued and changes nothing.
        with self.fake_cli_graphs():
            code, out, err = self.run_cli("maintenance", "run", "--json")
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(json.loads(out)["results"], [])

    def test_maintenance_run_one_task(self):
        self.store.db.close()
        store = Store(self.home / ".runtime")
        self.addCleanup(store.db.close)
        contexts = ContextStore(store)
        folder = Folder(self.repo)
        identity = {"host": "claude", "host_session_id": "hs-1",
                    "repository_id": repository_identity(folder),
                    "worktree": str(folder.root), "branch": "main",
                    "head": git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"],
                              {"kind": "worker_call_started", "event_id": "e1",
                               "payload": {}})
        queue = MaintenanceQueue(self.cfg, store, executor=FakeExecutor(),
                                 adapter=UnavailableMemoryAdapter(),
                                 bridge_dir=str(self.bridges),
                                 graph_store_factory=lambda task: GraphStore(
                                     store.root, GraphifySettings(
                                         enabled=True, python=str(sys.executable)),
                                     toolchain=dict(FAKE_TOOLCHAIN), builder=self.builds))
        task = queue.enqueue_stage(session["session_id"], "job-1:1",
                                   git(self.repo, "rev-parse", "HEAD"), 1)
        with self.fake_cli_graphs():
            code, out, err = self.run_cli("maintenance", "run", "--json", task["task_id"])
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(json.loads(out)["results"][0]["task_id"], task["task_id"])
        self.assertEqual(queue.task(task["task_id"])["state"], "done")


class RepeatAcceptanceTests(GraphRefreshWorld):
    """7a-review carry-over: an exact repeat acceptance of a failed or held
    refresh reuses that task (attempt-counted) instead of creating a new one,
    and Task 7b re-creates its stage export when the settled task released it."""

    def enqueued(self, queue, stage_id, commit, *, host_session_id="hs-1"):
        """Enqueue one stage refresh through a freshly enrolled session (each
        session needs one event before through_seq=1 is valid)."""
        session = self.enroll(host_session_id=host_session_id)
        self.contexts.append_event(session["session_id"],
                                   {"kind": "worker_call_started",
                                    "event_id": f"evt-{uuid.uuid4().hex[:12]}",
                                    "payload": {}})
        return queue.enqueue_stage(session["session_id"], stage_id, commit, 1)

    def test_an_exact_repeat_of_a_failed_task_reuses_it_attempt_counted(self):
        head = git(self.repo, "rev-parse", "HEAD")
        queue = self.queue()
        self.builds.error = ExtractionError("graphify extract failed (exit 1): boom")
        task = self.enqueued(queue, "job-1:1", head)
        # The world's configuration leaves no automatic retry: the failure
        # settles, and the settled task releases its frozen export.
        outcome = queue.run(task["task_id"])
        self.assertEqual(outcome["state"], "failed")
        self.assertFalse(Path(task["artifacts"]["export"]["path"]).exists())
        self.builds.error = None
        again = self.enqueued(queue, "job-1:1", head, host_session_id="hs-2")
        self.assertEqual(again["task_id"], task["task_id"])
        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["state"], "queued")
        self.assertGreaterEqual(again["attempt"], 1)  # attempt-counted, never reset
        # The reused task carries a fresh immutable export at its own path.
        export = Path(again["artifacts"]["export"]["path"])
        self.assertEqual(export, self.store.root / "graphs" / ".staging" / "exports"
                         / task["task_id"])
        self.assertTrue(export.is_dir())
        outcome = queue.run(task["task_id"])
        self.assertEqual(outcome["state"], "done")
        record = queue.graph_refresh_record(task["task_id"])
        self.assertEqual(record["state"], "ready")
        self.assertEqual(len(queue.tasks()), 1)  # reused, not duplicated
        self.assertFalse(export.exists())  # released again once settled

    def test_an_exact_repeat_of_a_held_task_reuses_it(self):
        head = git(self.repo, "rev-parse", "HEAD")
        queue = self.queue()
        self.builds.error = sandbox.BoundaryError("the sandbox probe could not run")
        task = self.enqueued(queue, "job-1:1", head)
        self.assertEqual(queue.run(task["task_id"])["state"], "held")
        # A held task keeps its export: it can still be retried once the setup
        # fact is fixed.
        self.assertTrue(Path(task["artifacts"]["export"]["path"]).is_dir())
        self.builds.error = None
        again = self.enqueued(queue, "job-1:1", head, host_session_id="hs-2")
        self.assertEqual(again["task_id"], task["task_id"])
        self.assertTrue(again["deduplicated"])
        self.assertEqual(again["state"], "queued")
        self.assertEqual(queue.run(task["task_id"])["state"], "done")
        self.assertEqual(queue.graph_refresh_record(task["task_id"])["state"], "ready")
        self.assertEqual(len(queue.tasks()), 1)

    def test_a_failed_task_with_a_different_snapshot_is_not_reused(self):
        queue = self.queue()
        self.builds.error = ExtractionError("boom")
        first = self.enqueued(queue, "job-1:1", git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(queue.run(first["task_id"])["state"], "failed")
        self.builds.error = None
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# two\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "two")
        later = self.accept_stage("job-1:1", queue=queue)
        self.assertNotEqual(later["task_id"], first["task_id"])
        self.assertFalse(later.get("deduplicated"))
        self.assertEqual(len(queue.tasks()), 2)


class StageExportRetentionTests(GraphRefreshWorld):
    """Task 7b: a settled graph task releases its frozen stage export once
    its refresh record settled and the task can no longer be retried."""

    def export_path(self, task):
        return Path(task["artifacts"]["export"]["path"])

    def test_a_done_refresh_releases_its_export(self):
        task = self.accept_stage("job-1:1")
        export = self.export_path(task)
        self.assertTrue(export.is_dir())
        self.assertEqual(self.run_task(task)["state"], "done")
        self.assertFalse(export.exists())
        # The refresh record and the published artifact survive the release.
        record = self.queue().graph_refresh_record(task["task_id"])
        self.assertEqual(record["state"], "ready")
        self.assertTrue((Path(record["artifact"]) / "manifest.json").is_file())

    def test_a_held_refresh_keeps_its_export_for_retry(self):
        self.builds.error = sandbox.BoundaryError("the sandbox probe could not run")
        task = self.accept_stage("job-1:1")
        self.assertEqual(self.run_task(task)["state"], "held")
        self.assertTrue(self.export_path(task).is_dir())

    def test_a_failed_refresh_without_attempts_left_releases_its_export(self):
        self.builds.error = ExtractionError("boom")
        task = self.accept_stage("job-1:1")
        self.assertEqual(self.run_task(task)["state"], "failed")
        self.assertFalse(self.export_path(task).exists())

    def test_a_failed_refresh_with_attempts_left_keeps_its_export(self):
        self.cfg.maintenance_transient_retries = 1
        self.builds.error = ExtractionError("boom")
        task = self.accept_stage("job-1:1")
        self.assertEqual(self.run_task(task)["state"], "failed")
        self.assertTrue(self.export_path(task).is_dir())


class StageBindingTests(GraphRefreshWorld):
    """Task 7b: every successful accepted-stage refresh publishes a stage
    binding — repository, worktree, scope, accepted snapshot/tree, graph id,
    created_at — plus the working-tree binding document later dispatch pins."""

    def test_a_ready_refresh_publishes_a_stage_binding(self):
        head = git(self.repo, "rev-parse", "HEAD")
        tree = git(self.repo, "rev-parse", f"{head}^{{tree}}")
        task = self.accept_stage("job-1:1", commit=head)
        self.assertEqual(self.run_task(task)["state"], "done")
        bindings = graph.read_stage_bindings(self.store.root)
        self.assertEqual(len(bindings), 1)
        record = bindings[0]
        self.assertEqual(record["schema"], graph.STAGE_BINDING_SCHEMA)
        self.assertEqual(record["task_id"], task["task_id"])
        self.assertEqual(record["stage_id"], "job-1:1")
        self.assertEqual(record["repository"]["id"], task["repository_id"])
        self.assertEqual(record["worktree"]["root"], task["worktree"])
        self.assertEqual(record["scope"], ".")
        self.assertEqual(record["snapshot"], head)
        self.assertEqual(record["tree"], tree)
        self.assertIsInstance(record["created_at"], float)
        self.assertIn("graph_id", record)
        # The binding document is a valid working-tree binding of the graph.
        document = json.loads(Path(record["binding"]).read_text())
        self.assertEqual(document["schema"], graph.BINDING_SCHEMA)
        self.assertEqual(document["graph_id"], record["graph_id"])
        self.assertEqual(document["snapshot"], head)
        self.assertEqual(document["context"], "working_tree")
        self.assertTrue(Path(document["artifact"]).is_dir())
        # The task's refresh record names the published binding.
        refresh = self.queue().graph_refresh_record(task["task_id"])
        self.assertEqual(refresh["binding"], record["binding"])
        self.assertEqual(refresh["stage_binding"],
                         str(graph.stage_bindings_dir(self.store.root)
                             / f"{task['task_id']}.json"))

    def test_only_a_ready_refresh_publishes_a_stage_binding(self):
        self.builds.error = ExtractionError("boom")
        task = self.accept_stage("job-1:1")
        self.assertEqual(self.run_task(task)["state"], "failed")
        self.assertEqual(graph.read_stage_bindings(self.store.root), [])
        # A later successful refresh of another stage publishes one.
        self.builds.error = None
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# two\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "two")
        second = self.accept_stage("job-1:2")
        self.run_task(second)
        bindings = graph.read_stage_bindings(self.store.root)
        self.assertEqual([b["stage_id"] for b in bindings], ["job-1:2"])

    def test_a_reused_refresh_publishes_the_same_binding_record(self):
        first = self.accept_stage("job-1:1")
        (self.repo / "README.md").write_text("Docs only\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "docs")
        second = self.accept_stage("job-1:2")
        queue = self.queue()
        queue.run(first["task_id"])
        queue.run(second["task_id"])
        bindings = graph.read_stage_bindings(self.store.root)
        self.assertEqual(len(bindings), 2)  # one per accepted stage
        self.assertEqual({b["graph_id"] for b in bindings},
                         {self.queue().graph_refresh_record(t["task_id"])["graph_id"]
                          for t in (first, second)})


class RestoreStageBindingTests(GraphRefreshWorld):
    """Task 7b: the state snapshot reports the newest stage binding with
    freshness relative to the current HEAD, and pending/held/failed
    refreshes explicitly, never as current."""

    def snapshot_binding(self, session_id):
        from agent_harness import restore
        return restore.state_snapshot(self.store, session_id)["graph_binding"]

    def test_the_newest_stage_binding_reports_with_freshness(self):
        session = self.enroll()
        sid = session["session_id"]
        head = git(self.repo, "rev-parse", "HEAD")
        task = self.accept_stage("job-1:1", commit=head, session_id=sid)
        self.run_task(task)
        binding = self.snapshot_binding(sid)
        refresh = self.queue().graph_refresh_record(task["task_id"])
        self.assertEqual(binding["graph_id"], refresh["graph_id"])
        self.assertEqual(binding["snapshot"], head)
        self.assertEqual(binding["task_id"], task["task_id"])
        self.assertEqual(binding["stage_id"], "job-1:1")
        self.assertEqual(binding["path"], refresh["binding"])
        self.assertEqual(binding["freshness"], "matches_working_tree")
        # The checkout moves past the accepted stage: the same graph, stale.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# later\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "later")
        binding = self.snapshot_binding(sid)
        self.assertEqual(binding["snapshot"], head)
        self.assertEqual(binding["freshness"], "stale_for_working_tree")

    def test_a_pending_refresh_is_explicit_and_the_older_graph_historical(self):
        session = self.enroll()
        sid = session["session_id"]
        first = self.accept_stage("job-1:1", session_id=sid)
        self.run_task(first)
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# two\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "two")
        second = self.accept_stage("job-1:2", session_id=sid)  # queued, pending
        binding = self.snapshot_binding(sid)
        self.assertEqual(binding["state"], "pending")
        self.assertEqual(binding["task_id"], second["task_id"])
        self.assertNotIn("graph_id", binding)  # never reported as current
        previous = binding["previous"]
        self.assertEqual(previous["snapshot"], first["accepted_snapshot"])
        self.assertEqual(previous["task_id"], first["task_id"])
        self.assertEqual(previous["freshness"], "historical")
        # Once the newest refresh settles ready, it is current again.
        self.run_task(second)
        binding = self.snapshot_binding(sid)
        self.assertEqual(binding["task_id"], second["task_id"])
        self.assertEqual(binding["freshness"], "matches_working_tree")

    def test_a_failed_refresh_is_explicit_and_never_current(self):
        session = self.enroll()
        sid = session["session_id"]
        self.builds.error = ExtractionError("boom")
        task = self.accept_stage("job-1:1", session_id=sid)
        self.run_task(task)
        binding = self.snapshot_binding(sid)
        self.assertEqual(binding["state"], "failed")
        self.assertEqual(binding["task_id"], task["task_id"])
        self.assertNotIn("graph_id", binding)
        self.assertIsNone(binding["previous"])

    def test_a_held_refresh_is_explicit_with_its_reason(self):
        session = self.enroll()
        sid = session["session_id"]
        self.builds.error = sandbox.BoundaryError("the sandbox probe could not run")
        task = self.accept_stage("job-1:1", session_id=sid)
        self.run_task(task)
        binding = self.snapshot_binding(sid)
        self.assertEqual(binding["state"], "held")
        self.assertNotIn("graph_id", binding)
        self.assertIn("sandbox", binding["reason"])


# -- outer host only --------------------------------------------------------

PROBE_TIMEOUT = 90


class ExtensionCapTests(GraphRefreshWorld):
    """7a-review carry-over: the native-extension measurement fails closed.

    Over ``EXTENSION_FILE_LIMIT`` the launch measurement used to truncate
    silently (a profile that admits only some of the extensions Python
    dlopens); it must raise BoundaryError naming the cap instead, so the
    refresh holds ``needs_setup`` rather than building under a profile that
    would die at import anyway."""

    def setUp(self):
        super().setUp()
        # graphify_runtime_roots caches per interpreter for the controller
        # process; the capped measurement must run for real, not hit a cache.
        maintenance._RUNTIME_ROOTS_CACHE.clear()
        self.addCleanup(maintenance._RUNTIME_ROOTS_CACHE.clear)

    def test_a_measurement_over_the_cap_fails_closed(self):
        interpreter = str(Path(sys.executable).resolve())
        self.assertGreater(
            len(maintenance._extension_load_files(Path(interpreter), None)), 1)
        with mock.patch.object(maintenance, "EXTENSION_FILE_LIMIT", 1), \
                self.assertRaises(sandbox.BoundaryError) as raised:
            maintenance.graphify_runtime_roots(interpreter)
        self.assertIn("1", str(raised.exception))  # names the cap
        self.assertIn("truncat", str(raised.exception))

    def test_a_measurement_under_the_cap_still_measures_every_file(self):
        interpreter = str(Path(sys.executable).resolve())
        files = maintenance._extension_load_files(Path(interpreter), None)
        with mock.patch.object(maintenance, "EXTENSION_FILE_LIMIT", len(files) + 1):
            roots = maintenance.graphify_runtime_roots(interpreter)
        self.assertTrue(roots["roots"])


def read_probe(path):
    """A real-interpreter probe that reads one file; exit 0 means it could."""
    script = ("import sys\n"
              "try:\n"
              "    with open(sys.argv[1], 'rb') as handle:\n"
              "        handle.read()\n"
              "except OSError:\n"
              "    sys.exit(1)\n")
    return [str(Path(sys.executable).resolve()), "-B", "-c", script, str(path)]


def shell_probe(command_text):
    """A real-interpreter probe running one shell command via /bin/sh -c."""
    script = ("import subprocess, sys\n"
              "sys.exit(subprocess.run(['/bin/sh', '-c', sys.argv[1]]).returncode)\n")
    return [str(Path(sys.executable).resolve()), "-B", "-c", script, command_text]


def connect_probe(target, port):
    """One python child that tries a TCP connect; exit 0 means it reached it."""
    script = ("import socket, sys\n"
              "try:\n"
              "    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)\n"
              "except OSError:\n"
              "    sys.exit(1)\n")
    return [str(Path(sys.executable).resolve()), "-B", "-c", script, target, str(port)]


class HelperManifestTests(GraphRefreshWorld):
    """The helper profile's manifest, validated everywhere (pure)."""

    def test_helper_manifest_is_valid_and_minimal(self):
        task = self.accept_stage("job-1:1")
        queue = self.queue()
        preparation = self.store.root / "graphs" / ".staging" / f"probe-{task['task_id']}"
        corpus, out = preparation / "corpus", preparation / "build"
        corpus.mkdir(parents=True, exist_ok=True)
        out.mkdir(exist_ok=True)
        manifest = maintenance.helper_build_manifest(
            task_id=task["task_id"],
            project_id=queue._storage_project(task["project_id"]),
            export_path=queue._stage_export_path(task),
            preparation=preparation, out_dir=out, temp_dir=preparation / "tmp",
            cache_dir=preparation / "cache", interpreter=str(Path(sys.executable).resolve()),
            runtime=self.store.root)
        self.assertEqual(manifest["component"], "helper")
        self.assertEqual(manifest["services"], [])  # no network, ever
        normalized = sandbox.validate_maintenance_manifest(
            manifest, runtime=self.store.root, protected=queue.protected_paths(task),
            maintenance_storage=str(self.store.root / "graphs" / ".staging"))
        export = str(Path(os.path.realpath(queue._stage_export_path(task))))
        self.assertIn(export, normalized["runtime_read_roots"])
        preparation_real = str(Path(os.path.realpath(preparation)))
        self.assertIn(preparation_real, normalized["runtime_read_roots"])
        for write in normalized["write_roots"]:
            # Writes stay strictly inside this build's staging/temp/cache roots.
            self.assertTrue(Path(write) == Path(preparation_real)
                            or Path(preparation_real) in Path(write).parents, write)

    def test_venv_interpreter_opens_only_the_venv_and_its_base(self):
        """A venv interpreter (the real Graphify layout: ~/.local/share/uv/
        tools/graphifyy/bin/python is a symlink whose directory parent holds
        pyvenv.cfg and site-packages) derives its roots from the real launch:
        the realpath'd venv root plus the base interpreter's measured roots
        and the exec spellings as load literals — never a whole ~/.local or
        the home directory."""
        task = self.accept_stage("job-1:1")
        queue = self.queue()
        tools = self.root / "tool-space"  # the ~/.local/share/uv/tools analog
        venv = tools / "graphifyy"
        site = venv / "lib" / "python3.14" / "site-packages"
        (site / "graphify").mkdir(parents=True)
        (site / "graphify" / "__init__.py").write_text("", encoding="utf-8")
        (venv / "pyvenv.cfg").write_text("home = /opt/homebrew/opt/python@3.14/bin\n",
                                        encoding="utf-8")
        base = Path(sys.executable).resolve()
        (venv / "bin").mkdir(parents=True, exist_ok=True)
        # A chained exec symlink, the /opt/homebrew/opt analog: bin/python
        # hops through an intermediate spelling before the base interpreter.
        hop = tools / "opt-python" / "bin" / "python3.14"
        hop.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(base, hop)
        os.symlink(hop, venv / "bin" / "python")
        interpreter = venv / "bin" / "python"
        preparation = self.store.root / "graphs" / ".staging" / f"probe-{task['task_id']}"
        (preparation / "corpus").mkdir(parents=True, exist_ok=True)
        (preparation / "build").mkdir(exist_ok=True)
        manifest = maintenance.helper_build_manifest(
            task_id=task["task_id"],
            project_id=queue._storage_project(task["project_id"]),
            export_path=queue._stage_export_path(task),
            preparation=preparation, out_dir=preparation / "build",
            temp_dir=preparation / "tmp", cache_dir=preparation / "cache",
            interpreter=str(interpreter), runtime=self.store.root)
        roots = manifest["read_roots"] + manifest["runtime_read_roots"]
        venv_real = str(Path(os.path.realpath(venv)))
        self.assertIn(venv_real, roots)  # pyvenv.cfg + site-packages readable
        for root in sandbox.executable_runtime_roots(str(base)):
            self.assertIn(root, roots)  # the base interpreter's measured roots
        for root in roots:
            # Never wider than the venv: uv's tools directory, ~/.local and
            # the home directory stay closed.
            self.assertFalse(Path(root) in Path(venv_real).parents, root)
        derived = maintenance.graphify_runtime_roots(str(interpreter))
        self.assertIn(str(interpreter), derived["library_paths"])
        self.assertIn(str(hop), derived["library_paths"])  # every hop spelling
        self.assertIn(str(base), derived["library_paths"])
        # The whole manifest still validates against runtime and protected.
        sandbox.validate_maintenance_manifest(
            manifest, runtime=self.store.root, protected=queue.protected_paths(task),
            maintenance_storage=str(graph.staging_area(self.store.root)))

    def test_extension_dylib_roots_are_measured(self):
        """Native extensions dlopen at runtime (_ssl, tree-sitter bindings)
        link their OWN non-system dylibs — openssl@3 on this host — which the
        interpreter binary's otool walk never sees; without their roots the
        sandboxed build dies at `import ssl` (first outer-host run). The
        launch's roots must carry every extension's measured roots and load
        spellings."""
        base = Path(sys.executable).resolve()
        extensions = sorted((base.parent.parent / "lib").glob("python*/lib-dynload/_ssl*.so"))
        if not extensions:
            self.skipTest("this interpreter ships no _ssl lib-dynload extension")
        extension = extensions[0]
        # A fake venv whose site-packages carry a native extension linked
        # against a non-system dylib (the tree-sitter analog: symlinked to
        # the real _ssl.so, whose otool -L lists openssl@3).
        venv = self.root / "tool-space" / "graphifyy"
        site = venv / "lib" / "python3.14" / "site-packages"
        site.mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /opt/homebrew/opt/python@3.14/bin\n",
                                        encoding="utf-8")
        (venv / "bin").mkdir(parents=True, exist_ok=True)
        os.symlink(base, venv / "bin" / "python")
        os.symlink(extension, site / "_tree_sitter.so")
        derived = maintenance.graphify_runtime_roots(str(venv / "bin" / "python"))
        expected_roots = set(sandbox.executable_runtime_roots(str(extension)))
        self.assertLessEqual(expected_roots, set(derived["roots"]))
        for spelling in sandbox.executable_library_paths(str(extension)):
            self.assertIn(spelling, derived["library_paths"])
        # The non-system keg the interpreter itself does not link (openssl@3
        # here) is exactly the root the first outer-host run lacked.
        gained = expected_roots - set(sandbox.executable_runtime_roots(str(base)))
        for root in gained:
            self.assertIn(root, derived["roots"])
        self.assertTrue(gained, "this host's _ssl should link a non-system dylib")
        # Still no whole /opt/homebrew or home directory among the roots.
        for root in derived["roots"]:
            self.assertNotIn(root, sandbox.TOO_BROAD_INSTALL_ROOTS)
            self.assertNotEqual(Path(root), Path.home())


class OuterHostHelperTests(GraphRefreshWorld):
    """Real sandbox-exec + real Graphify: the manager runs these outside."""

    def helper_launch(self, command, task=None, worktree=None):
        """The sandboxed argv for `command` under the task's helper profile."""
        task = task or self.accept_stage()
        queue = self.queue()
        wrapper = queue._graph_command_wrapper(task)
        preparation = self.store.root / "graphs" / ".staging" / f"probe-{task['task_id']}"
        (preparation / "corpus").mkdir(parents=True, exist_ok=True)
        out_dir = preparation / "build"
        out_dir.mkdir(exist_ok=True)
        return task, wrapper(list(command), preparation / "corpus", out_dir)

    def test_real_graphify_build_under_the_helper_profile_succeeds(self):
        host_only.skip_unless_outer_host(
            self, why="the helper profile needs a real nested sandbox-exec")
        if not HAVE_GRAPHIFY:
            self.skipTest(f"graphify interpreter not installed: {GRAPHIFY_PYTHON}")
        self.cfg.graphify = {"enabled": True, "python": GRAPHIFY_PYTHON}
        queue = MaintenanceQueue(self.cfg, self.store, adapter=UnavailableMemoryAdapter(),
                                 bridge_dir=str(self.bridges))
        task = self.accept_stage(queue=queue)
        outcome = queue.run(task["task_id"])
        self.assertEqual(outcome["state"], "done", outcome)
        record = queue.graph_refresh_record(task["task_id"])
        self.assertEqual(record["state"], "ready")
        self.assertTrue((Path(record["artifact"]) / "manifest.json").is_file())
        manifest = json.loads((Path(record["artifact"]) / "manifest.json").read_text())
        self.assertEqual(manifest["build"]["model_usage"], "none")

    def test_helper_reads_only_its_own_export_and_writes_only_staging(self):
        host_only.skip_unless_outer_host(
            self, why="the helper boundary needs a real nested sandbox-exec")
        first = self.accept_stage("job-1:1")
        second = self.accept_stage("job-1:2")
        queue = self.queue()
        export = Path(queue.task(first["task_id"])["artifacts"]["export"]["path"])
        other = Path(second["artifacts"]["export"]["path"])
        canary = self.root / "task-owned-canary.txt"
        canary.write_text("secret\n")
        outside = self.root / "outside-target.txt"

        def sandboxed(command):
            return subprocess.run(self.helper_launch(command, task=first)[1]["argv"],
                                  capture_output=True, text=True, timeout=PROBE_TIMEOUT)

        # Own export readable; another task's export and an outside canary not.
        self.assertEqual(sandboxed(read_probe(export / "lib" / "core.py")).returncode, 0)
        self.assertNotEqual(sandboxed(read_probe(other / "lib" / "core.py")).returncode, 0)
        self.assertNotEqual(sandboxed(read_probe(canary)).returncode, 0)
        # Writes stay inside the build's staging roots.
        preparation = self.store.root / "graphs" / ".staging" / f"probe-{first['task_id']}"
        self.assertNotEqual(sandboxed(shell_probe(f"echo pwned > {outside}")).returncode, 0)
        self.assertFalse(outside.exists())
        self.assertEqual(sandboxed(shell_probe(
            f"echo ok > {preparation / 'build' / 'w.txt'}")).returncode, 0)
        self.assertEqual((preparation / "build" / "w.txt").read_text(), "ok\n")
        # No network: a loopback connect is denied.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        self.assertNotEqual(sandboxed(connect_probe("127.0.0.1", port)).returncode, 0)


if __name__ == "__main__":
    unittest.main()
