"""Stage 5 Task 2a: durable interactive sessions and controller context events.

A context session is the durable record of one interactive manager
conversation: the controller appends lifecycle events (worker calls, loops,
reviews, accepted stages, pauses, approvals) to it through
``agent_harness.context``, so authoritative state can be re-injected after a
compaction without trusting the compacted summary. Everything here runs
in-sandbox: the worker-call paths use the scripted-Popen pattern of
``tests.test_worker`` (no detached runner), and the loop paths use
``tests.test_fix_loop``'s scripted fake over a real Store.
"""
import contextlib
import io
import json
import os
import sys
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli
from agent_harness import worker as worker_module
from agent_harness.config import Config
from tests.profile_fixtures import LegacyConfig
from agent_harness.engine import Engine
from agent_harness.folder import Folder
from agent_harness.loops import FixLoops
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_fix_loop import FakeWorkers, blocking, ok, passing
from test_worker import STAGE, FolderTestCase, git

try:  # Task 2a adds the context store; keep the import failure readable at RED
    from agent_harness import context
    from agent_harness.context import ContextStore
except ImportError as missing:  # pragma: no cover - the RED state only
    context = missing


def identity(host="claude", host_session_id="hs-1", **extra):
    """One host session identity, as the controller or caller derives it."""
    return {"host": host, "host_session_id": host_session_id,
            "repository_id": "r-abc123", "worktree": "/w", "branch": "main",
            "head": "b" * 40, "profile_hash": "p" * 16, "job_id": None,
            "owner_generation": 0, **extra}


class ContextTestCase(FolderTestCase):
    """A real Store plus its ContextStore, on a temp runtime."""

    def setUp(self):
        super().setUp()
        self.store = Store(self.root / "runtime")
        self.contexts = ContextStore(self.store)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def enroll(self, **kwargs):
        session = self.contexts.open_session(identity(**kwargs))
        self.assertIn("session_id", session)
        return session

    def rows(self, table="context_events"):
        return self.store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def kinds(self, session_id, after=0, limit=50):
        return [event["kind"] for event in self.contexts.events_after(session_id, after, limit)]


class ReplayTests(ContextTestCase):
    def test_event_replay_is_ordered_and_idempotent(self):
        session = self.enroll()
        sid = session["session_id"]
        for index in range(3):
            seq = self.contexts.append_event(sid, {"kind": f"step{index}",
                                                   "event_id": f"evt-{index}",
                                                   "payload": {"n": index}})
            self.assertEqual(seq, index + 1)
        replay = self.contexts.events_after(sid, 0, 10)
        self.assertEqual([event["seq"] for event in replay], [1, 2, 3])
        self.assertEqual([event["kind"] for event in replay], ["step0", "step1", "step2"])
        self.assertTrue(all(event["seq"] < later["seq"]
                            for event, later in zip(replay, replay[1:])))
        for event in replay:
            self.assertEqual(event["source"], "controller")
            self.assertIs(event["authority"], True)
            self.assertIsInstance(event["timestamp"], float)
            self.assertEqual(event["session_id"], sid)
            self.assertEqual(event["schema_version"], context.CONTEXT_SCHEMA_VERSION)
        # Idempotent replay: re-appending an event by its event_id returns the
        # original seq and inserts nothing.
        again = self.contexts.append_event(sid, {"kind": "step1", "event_id": "evt-1",
                                                 "payload": {"n": "changed"}})
        self.assertEqual(again, 2)
        self.assertEqual(self.rows(), 3)
        self.assertEqual(self.contexts.events_after(sid, 1, 10)[0]["payload"], {"n": 1})
        # The bound is honored: events_after returns at most `limit` events.
        self.assertEqual(len(self.contexts.events_after(sid, 0, 2)), 2)
        self.assertEqual(self.contexts.events_after(sid, 3, 10), [])

    def test_worker_completion_after_snapshot_is_replayed(self):
        session = self.enroll()
        sid = session["session_id"]
        started = self.contexts.append_event(sid, {"kind": "worker_call_started",
                                                   "event_id": "call-1-start",
                                                   "payload": {"call_id": "call1"}})
        snapshot = self.contexts.snapshot_input(sid, started)
        self.assertTrue(snapshot.is_file())
        self.assertEqual(snapshot.parent.parent, self.store.root / "context")
        before = snapshot.read_text()
        self.assertEqual(len(before.splitlines()), 1)
        # A worker finishing after the snapshot must appear in events_after.
        self.contexts.append_event(sid, {"kind": "worker_call_finished",
                                         "event_id": "call-1-finish",
                                         "payload": {"call_id": "call1", "state": "finished",
                                                     "checks_passed": True}})
        replay = self.contexts.events_after(sid, started, 10)
        self.assertEqual([event["kind"] for event in replay], ["worker_call_finished"])
        self.assertEqual(replay[0]["payload"]["checks_passed"], True)
        # The snapshot is immutable: the later event never leaks into it.
        self.assertEqual(snapshot.read_text(), before)
        again = self.contexts.snapshot_input(sid, started)
        self.assertEqual(again, snapshot)  # same content, same path

    def test_duplicate_event_id_inserts_nothing(self):
        session = self.enroll()
        sid = session["session_id"]
        first = self.contexts.append_event(sid, {"kind": "worker_call_started",
                                                 "event_id": "dup", "payload": {"a": 1}})
        second = self.contexts.append_event(sid, {"kind": "worker_call_started",
                                                  "event_id": "dup", "payload": {"a": 2}})
        self.assertEqual(second, first)
        self.assertEqual(self.rows(), 1)
        self.assertEqual(self.contexts.events_after(sid, 0, 10)[0]["payload"], {"a": 1})

    def test_payload_secrets_are_redacted(self):
        session = self.enroll()
        sid = session["session_id"]
        planted = "sk-live-SECRET-0123456789"
        self.contexts.append_event(sid, {"kind": "worker_call_started", "event_id": "s1",
                                         "payload": {"api_token": planted, "password": "hunter2",
                                                     "branch": "main",
                                                     "nested": {"auth_key": planted, "name": "ok"},
                                                     "items": [{"secret_hint": "x"}]}})
        (stored,) = self.contexts.events_after(sid, 0, 10)
        self.assertEqual(stored["payload"]["api_token"], "[redacted]")
        self.assertEqual(stored["payload"]["password"], "[redacted]")
        self.assertEqual(stored["payload"]["nested"]["auth_key"], "[redacted]")
        self.assertEqual(stored["payload"]["nested"]["name"], "ok")
        self.assertEqual(stored["payload"]["items"][0]["secret_hint"], "[redacted]")
        self.assertEqual(stored["payload"]["branch"], "main")
        self.assertNotIn(planted, json.dumps(stored))
        # The planted secret never reaches storage at all.
        self.assertNotIn(planted, (self.store.root / "context_events.jsonl").read_text())
        # The controller path redacts the same way.
        seq = context.controller_event(self.store, "pause", subject="job-9", job_id="job-9",
                                       payload={"credential": planted, "job_id": "job-9"})
        self.assertTrue(seq)
        event = self.contexts.events_after(sid, 0, 10)[-1]
        self.assertEqual(event["payload"]["credential"], "[redacted]")
        self.assertNotIn(planted, json.dumps(event))

    def test_jsonl_mirror_rebuilds_events(self):
        session = self.enroll()
        sid = session["session_id"]
        for index in range(3):
            self.contexts.append_event(sid, {"kind": f"step{index}",
                                             "event_id": f"evt-{index}", "payload": {"n": index}})
        mirror = self.store.root / "context_events.jsonl"
        self.assertTrue(mirror.is_file())
        lines = [json.loads(line) for line in mirror.read_text().splitlines()]
        self.assertEqual([line["event_id"] for line in lines if line.get("record", "event") == "event"],
                         ["evt-0", "evt-1", "evt-2"])
        # Exactly one session line, the current-session pointer, and one line
        # per event — a later export never rewrites a row the mirror already
        # carries (the pointer line records the active-session pointer that
        # 2b added so rebuild restores it).
        self.assertEqual([line.get("record") for line in lines],
                         ["session", "pointer", "event", "event", "event"])
        self.contexts.export()
        self.assertEqual(len(mirror.read_text().splitlines()), 5)
        # A damaged database loses the rows; the mirror rebuilds them.
        with self.store.db:
            self.store.db.execute("DELETE FROM context_events")
            self.store.db.execute("DELETE FROM context_sessions")
        self.assertEqual(self.contexts.events_after(sid, 0, 10), [])
        rebuilt = self.contexts.rebuild_from_jsonl()
        self.assertEqual(rebuilt["events"], 3)
        replay = self.contexts.events_after(sid, 0, 10)
        self.assertEqual([event["event_id"] for event in replay], ["evt-0", "evt-1", "evt-2"])
        self.assertEqual([event["seq"] for event in replay], [1, 2, 3])
        self.assertEqual(replay[2]["payload"], {"n": 2})
        self.assertEqual(self.contexts.session(sid)["host_session_id"], "hs-1")
        # Rebuilding again inserts nothing new (idempotent by event_id).
        self.contexts.rebuild_from_jsonl()
        self.assertEqual(len(self.contexts.events_after(sid, 0, 10)), 3)


class MigrationTests(ContextTestCase):
    def test_migration_is_additive_and_idempotent(self):
        # A store from before the change: old tables and rows, no context ones.
        self.store.save({"id": "old-job", "status": "queued"})
        self.store.event("runtime_initialized", profile="manager")
        self.store.add_approval("old-job", "install", {"binary": "git", "package": "git"}, "why")
        with self.store.db:
            self.store.db.execute("DROP TABLE context_events")
            self.store.db.execute("DROP TABLE context_sessions")
            self.store.db.execute("DROP TABLE context_snapshots")
            self.store.db.execute("DELETE FROM meta WHERE key='context_schema_version'")
        self.assertEqual(self.store.db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'context_%'").fetchone()[0], 0)

        reopened = Store(self.root / "runtime")
        self.addCleanup(reopened.db.close)
        tables = {row[0] for row in reopened.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'context_%'")}
        # Task 4 added context_snapshots beside the 2a tables (additive).
        self.assertEqual(tables, {"context_sessions", "context_events", "context_snapshots"})
        # Additive: every pre-existing row survives untouched.
        self.assertEqual(reopened.jobs(), [{"id": "old-job", "status": "queued"}])
        self.assertEqual(reopened.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)
        self.assertEqual(len(reopened.approvals(job_id="old-job")), 1)
        self.assertEqual(reopened.meta("context_schema_version"), context.CONTEXT_SCHEMA_VERSION)

        # Running the migration twice is a no-op: same schema, same rows.
        before = reopened.db.execute(
            "SELECT name, sql FROM sqlite_master WHERE name LIKE 'context_%' ORDER BY name").fetchall()
        again = Store(self.root / "runtime")
        self.addCleanup(again.db.close)
        self.assertEqual(again.db.execute(
            "SELECT name, sql FROM sqlite_master WHERE name LIKE 'context_%' ORDER BY name").fetchall(),
            before)
        self.assertEqual(again.meta("context_schema_version"), context.CONTEXT_SCHEMA_VERSION)
        self.assertEqual(again.jobs(), [{"id": "old-job", "status": "queued"}])


class SessionIdentityTests(ContextTestCase):
    def test_open_session_is_idempotent_per_host_session(self):
        first = self.enroll()
        for field in ("schema_version", "session_id", "job_id", "host", "host_session_id",
                      "repository_id", "worktree", "branch", "head", "profile_hash",
                      "owner_generation", "state"):
            self.assertIn(field, first)
        self.assertEqual(first["state"], "active")
        again = self.contexts.open_session(identity(head="c" * 40))  # same host session
        self.assertEqual(again["session_id"], first["session_id"])
        self.assertEqual(self.rows("context_sessions"), 1)
        self.assertEqual(self.contexts.current_session()["session_id"], first["session_id"])
        # A different host session identity opens a second session and the
        # controller's current pointer moves to it.
        second = self.enroll(host_session_id="hs-2")
        self.assertNotEqual(second["session_id"], first["session_id"])
        self.assertEqual(self.rows("context_sessions"), 2)
        self.assertEqual(self.contexts.current_session()["session_id"], second["session_id"])
        self.assertTrue(self.contexts.events_after(first["session_id"], 0, 10) is not None)

    def test_identity_is_derived_from_the_environment(self):
        # Hermetic: every case names its whole environment, so the suite passes
        # inside a worker sandbox and in a Claude Code or Codex host shell
        # (where CLAUDECODE/CLAUDE_CODE_SESSION_ID really are set).
        derive = context.derive_identity
        # Claude Code names its session CLAUDE_CODE_SESSION_ID; the old
        # CLAUDE_SESSION_ID spelling stays as a secondary alias.
        self.assertEqual(derive({"CLAUDE_CODE_SESSION_ID": "cs-1", "CLAUDECODE": "1"}),
                         {"host": "claude", "host_session_id": "cs-1"})
        self.assertEqual(derive({"CLAUDE_SESSION_ID": "legacy-1"}),
                         {"host": "claude", "host_session_id": "legacy-1"})
        self.assertEqual(derive({"CLAUDE_CODE_SESSION_ID": "cs-1", "CLAUDE_SESSION_ID": "legacy-1"}),
                         {"host": "claude", "host_session_id": "cs-1"})
        # A Codex manager launched from inside a Claude session (the Stage 2
        # benchmark did exactly that): the Codex session id is paired with its
        # own host, so an inherited CLAUDECODE cannot relabel it "claude".
        self.assertEqual(derive({"CODEX_SESSION_ID": "xs-1", "CLAUDECODE": "1"}),
                         {"host": "codex", "host_session_id": "xs-1"})
        self.assertEqual(derive({"CODEX_THREAD_ID": "xt-1", "CLAUDECODE": "1"}),
                         {"host": "codex", "host_session_id": "xt-1"})
        self.assertEqual(derive({"CODEX_SESSION_ID": "xs-1", "CODEX_THREAD_ID": "xt-1"}),
                         {"host": "codex", "host_session_id": "xs-1"})
        # Both hosts' session ids and no explicit override: ambiguous, and
        # derivation says so instead of guessing (the caller passes the pair).
        self.assertIsNone(derive({"CLAUDE_CODE_SESSION_ID": "cs-1", "CODEX_SESSION_ID": "xs-1"}))
        self.assertIsNone(derive({"CLAUDE_SESSION_ID": "legacy-1", "CODEX_THREAD_ID": "xt-1"}))
        # AGENT_MANAGER_HOST settles an otherwise ambiguous environment.
        self.assertEqual(derive({"CLAUDE_CODE_SESSION_ID": "cs-1", "CODEX_SESSION_ID": "xs-1",
                                 "AGENT_MANAGER_HOST": "codex"}),
                         {"host": "codex", "host_session_id": "xs-1"})
        self.assertIsNone(derive({"CLAUDE_CODE_SESSION_ID": "cs-1", "CODEX_SESSION_ID": "xs-1",
                                  "AGENT_MANAGER_HOST": "gemini"}))
        # The explicit override pair always wins, even over both hosts' ids.
        self.assertEqual(derive({"AGENT_MANAGER_SESSION_ID": "am-1", "AGENT_MANAGER_HOST": "claude",
                                 "CLAUDE_CODE_SESSION_ID": "cs-1", "CODEX_SESSION_ID": "xs-1"}),
                         {"host": "claude", "host_session_id": "am-1"})
        self.assertEqual(derive({"AGENT_MANAGER_SESSION_ID": "am-2"}),
                         {"host": "unknown", "host_session_id": "am-2"})
        # A host flag alone is not an identity, and neither is an empty one.
        self.assertIsNone(derive({"CLAUDECODE": "1"}))
        self.assertIsNone(derive({}))
        self.assertIsNone(derive({"CLAUDE_CODE_SESSION_ID": "", "CODEX_SESSION_ID": ""}))


class DeadRunnerPopen:
    """A Popen stand-in for the detached runner only (the ScriptedPi pattern
    of tests.test_worker): runner launches die at once, everything else —
    git, snapshots — goes to the real Popen."""

    def __init__(self):
        self.real = worker_module.subprocess.Popen

    def __call__(self, cmd, **kwargs):
        if cmd and cmd[0] == sys.executable:  # the detached runner
            return types.SimpleNamespace(pid=4321)
        return self.real(cmd, **kwargs)


class ControllerEventTests(ContextTestCase):
    """The controller emission points, over a real Store and scripted workers."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        LegacyConfig(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")

    def test_unenrolled_calls_append_no_context_events(self):
        fake = FakeWorkers(self.root, self.repo)
        fake.store = self.store  # the real store, so emission is observable
        fake.calls, fake.reviews = [ok()], [passing()]
        loops = FixLoops(fake)
        loops._spawn_driver = lambda loop_id, log: None
        spec = self.root / "approved.md"
        spec.write_text("The greeting work, approved.\n")
        started = loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                              review_spec=spec, rounds=1)
        self.assertEqual(started["status"], "started", started)
        loops.drive(started["loop_id"])
        self.store.add_approval("job-1", "install", {"binary": "git", "package": "git"}, "why")
        engine = Engine(self.cfg, self.store, None, None)
        engine.pause({"id": "job-1", "status": "running", "folder": str(self.repo)}, "paused_review",
                     "Revision limit reached")
        # No interactive session was ever enrolled: nothing may be appended.
        self.assertEqual(self.rows(), 0)
        self.assertEqual(self.rows("context_sessions"), 0)
        self.assertFalse((self.store.root / "context_events.jsonl").exists())

    def test_enrolled_loop_lifecycle_is_captured(self):
        session = self.enroll()
        sid = session["session_id"]
        fake = FakeWorkers(self.root, self.repo)
        fake.store = self.store
        fake.calls, fake.reviews = [ok(), ok()], [blocking("important", "a.py"), passing()]
        loops = FixLoops(fake)
        loops._spawn_driver = lambda loop_id, log: None
        spec = self.root / "approved.md"
        spec.write_text("The greeting work, approved.\n")
        started = loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                              review_spec=spec, rounds=2)
        record = loops.drive(started["loop_id"])
        self.assertEqual(record["state"], "passed", record)
        events = self.contexts.events_after(sid, 0, 50)
        kinds = [event["kind"] for event in events]
        self.assertEqual(kinds[0], "loop_started")
        self.assertEqual(kinds[-1], "loop_ended")
        self.assertEqual(events[0]["payload"]["call_id"], started["call_id"])
        self.assertEqual(events[-1]["payload"]["state"], "passed")
        for event in events:
            self.assertEqual(event["source"], "controller")
            self.assertIs(event["authority"], True)
            self.assertTrue(event["event_id"].startswith(sid))
        # Restarting the same loop's emission is idempotent: the deterministic
        # event ids reconcile instead of duplicating.
        loops._finish(record["loop_id"], record, "stopped", "again")
        self.assertEqual(len(self.contexts.events_after(sid, 0, 50)),
                         len(events) + 0)

    def test_enrolled_worker_call_lifecycle_is_captured(self):
        session = self.enroll()
        sid = session["session_id"]
        workers = WorkerCalls(self.cfg, self.store, self.home)
        with mock.patch.object(worker_module.subprocess, "Popen", DeadRunnerPopen()):
            result = workers.start(self.repo, STAGE, ["read"])
        self.assertEqual(result["status"], "started", result)
        call_id = result["call_id"]
        started = self.contexts.events_after(sid, 0, 50)
        self.assertEqual([event["kind"] for event in started], ["worker_call_started"])
        self.assertEqual(started[0]["payload"]["call_id"], call_id)
        self.assertEqual(started[0]["payload"]["title"], STAGE["title"])
        self.assertEqual(started[0]["event_id"], f"{sid}:worker_call_started:{call_id}")

        call_dir, spec, _ = workers.read(call_id)
        report = json.dumps({"summary": "did it", "complete": True, "status": "done",
                             "checks": [], "risks": "none"})
        workers.finish(call_dir, spec, Folder(self.repo), report, None,
                       checks=[{"command": "true", "passed": True}])
        events = self.contexts.events_after(sid, 0, 50)
        finished = events[-1]
        self.assertEqual(finished["kind"], "worker_call_finished")
        self.assertEqual(finished["payload"]["call_id"], call_id)
        self.assertEqual(finished["payload"]["state"], "finished")
        self.assertIs(finished["payload"]["complete"], True)
        self.assertIs(finished["payload"]["checks_passed"], True)
        self.assertEqual([event["kind"] for event in events],
                         ["worker_call_started", "worker_call_finished"])

    def test_enrolled_review_finish_carries_verdicts(self):
        session = self.enroll()
        sid = session["session_id"]
        workers = WorkerCalls(self.cfg, self.store, self.home)
        call_id = "reviewcall01"
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        base = Folder(self.repo).snapshot(None, "review base", self.root / "scratch")
        spec = {"call_id": call_id, "folder": str(self.repo), "repository": str(self.repo),
                "cwd": str(self.repo), "stage": {"title": "Task review", "role": "task_review"},
                "tools": ["read"], "requires": [], "writable_paths": [], "job": "job-7",
                "base": base, "created_at": 0, "worker_runtime": "pi"}
        (call_dir / "call.json").write_text(json.dumps(spec))
        (call_dir / "status.json").write_text(json.dumps({"state": "starting", "created_at": 0}))
        report = json.dumps({"summary": "reviewed", "complete": True, "status": "done",
                             "checks": [{"command": "rev", "passed": True, "evidence": "ok"}],
                             "risks": "none", "spec_verdict": "pass", "quality_verdict": "fail",
                             "findings": [{"severity": "important", "file": "a.py",
                                           "evidence": "e", "recommendation": "r"}]})
        workers.finish(call_dir, spec, Folder(self.repo), report, None)
        events = self.contexts.events_after(sid, 0, 50)
        self.assertEqual([event["kind"] for event in events],
                         ["worker_call_finished", "review_finished"])
        review = events[-1]
        self.assertEqual(review["job_id"], "job-7")
        self.assertEqual(review["payload"]["spec_verdict"], "pass")
        self.assertEqual(review["payload"]["quality_verdict"], "fail")
        self.assertEqual(review["payload"]["findings"], 1)
        self.assertIsNotNone(review["artifact_ref"])
        self.assertTrue(Path(review["artifact_ref"]).is_file())

    def test_enrolled_pause_and_approval_events_are_captured(self):
        session = self.enroll()
        sid = session["session_id"]
        engine = Engine(self.cfg, self.store, None, None)
        engine.pause({"id": "job-1", "status": "running", "folder": str(self.repo)},
                     "paused_review", "Revision limit reached")
        approval = self.store.add_approval("job-1", "write_outside", {"path": "/tmp/x"},
                                           "the worker needs it")
        self.store.decide_approval(approval, "approved")
        kinds = self.kinds(sid)
        self.assertEqual(kinds, ["pause", "approval_requested", "approval_decided"])
        pause = self.contexts.events_after(sid, 0, 50)[0]
        self.assertEqual(pause["payload"]["job_id"], "job-1")
        self.assertEqual(pause["payload"]["status"], "paused_review")
        self.assertIn("Revision limit", pause["payload"]["reason"])
        decided = self.contexts.events_after(sid, 0, 50)[-1]
        self.assertEqual(decided["payload"]["approval_id"], approval)
        self.assertEqual(decided["payload"]["status"], "approved")

    def test_enrolled_stage_acceptance_is_captured(self):
        session = self.enroll()
        sid = session["session_id"]
        base = Folder(self.repo).snapshot(None, "test base", self.root / "scratch")
        engine = Engine(self.cfg, self.store, None, types.SimpleNamespace(graph_refs=lambda ids: []))
        job = {"id": "job-1", "status": "running", "folder": str(self.repo),
               "repository": str(self.repo), "stages": [dict(STAGE)], "stage_index": 0,
               "report": "r", "review": {"handoff": "h", "verdict": "approve"},
               "worker_calls": [], "stage_base": base, "reviewed": base, "phase": "accept",
               "answered_by": None}
        engine.accept(job)
        (event,) = self.contexts.events_after(sid, 0, 50)
        self.assertEqual(event["kind"], "stage_accepted")
        self.assertEqual(event["job_id"], "job-1")
        self.assertEqual(event["payload"]["stage"], 1)


class ContextCliTests(ContextTestCase):
    """`interactive session start|status` and `interactive events`."""

    def setUp(self):
        super().setUp()
        LegacyConfig(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home_config)

    @property
    def home_config(self):
        return self.home / "config.json"

    @property
    def home(self):
        home = self.root / "cli-home"
        home.mkdir(exist_ok=True)
        return home

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            # Each CLI invocation leaves its SQLite connection to the garbage
            # collector (the harness's existing behavior); keep that warning
            # out of the captured stderr (the test_manager_interfaces rule).
            warnings.simplefilter("ignore", ResourceWarning)
            # Hermetic identity: neutralize every environment variable
            # derive_identity reads, so a Claude Code or Codex host shell
            # (CLAUDECODE/CLAUDE_CODE_SESSION_ID really set there) cannot leak
            # an identity into the CLI under test.
            with mock.patch.dict(os.environ, {key: "" for key in context.IDENTITY_ENV_KEYS},
                                 clear=False):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        cli.main(["--home", str(self.home), *argv])
                        code = 0
                    except SystemExit as exc:
                        code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_session_start_status_and_events(self):
        code, out, err = self.run_cli("interactive", "session", "start", "--host",
                                      "claude", "--host-session-id", "hs-1",
                                      "--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""), err)
        session = json.loads(out)
        self.assertEqual((session["host"], session["host_session_id"]), ("claude", "hs-1"))
        self.assertEqual(session["branch"], "main")
        self.assertEqual(session["head"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(session["repository_id"], context.repository_identity(Folder(self.repo)))
        # Idempotent for the same host session identity.
        code, out2, _ = self.run_cli("interactive", "session", "start", "--host", "claude",
                                     "--host-session-id", "hs-1", "--folder", str(self.repo))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out2)["session_id"], session["session_id"])

        code, out3, _ = self.run_cli("interactive", "session", "status")
        self.assertEqual(code, 0)
        status = json.loads(out3)
        self.assertEqual(status["session"]["session_id"], session["session_id"])
        self.assertEqual(status["events"], 0)

        # A controller event through the same runtime becomes visible, bounded.
        context.controller_event(Store(self.home / ".runtime"), "worker_call_started",
                                 subject="call1", payload={"call_id": "call1"})
        context.controller_event(Store(self.home / ".runtime"), "worker_call_finished",
                                 subject="call1", payload={"call_id": "call1", "state": "finished"})
        code, out4, _ = self.run_cli("interactive", "events", "--after", "0", "--limit", "1")
        self.assertEqual(code, 0)
        limited = json.loads(out4)
        self.assertEqual([event["kind"] for event in limited], ["worker_call_started"])
        code, out5, _ = self.run_cli("interactive", "events", "--after", "1")
        self.assertEqual([event["kind"] for event in json.loads(out5)], ["worker_call_finished"])

    def run_in_env(self, env, *argv):
        """Run one CLI argv under a hermetic identity environment: every
        variable derive_identity reads is neutralized first, then `env` sets
        exactly the case under test (a host shell's CLAUDECODE or a leaked
        session id can never interfere). Returns (code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        patch = {key: "" for key in context.IDENTITY_ENV_KEYS}
        patch.update(env)
        with mock.patch.dict(os.environ, patch, clear=False), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                cli.main(["--home", str(self.home), *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_session_start_derives_the_identity_from_the_environment(self):
        # A real Claude Code shell's shape: CLAUDE_CODE_SESSION_ID names the
        # session, CLAUDECODE is merely the host flag.
        code, out, _ = self.run_in_env({"CLAUDE_CODE_SESSION_ID": "env-9", "CLAUDECODE": "1"},
                                       "interactive", "session", "start", "--folder", str(self.repo))
        self.assertEqual(code, 0)
        session = json.loads(out)
        self.assertEqual((session["host"], session["host_session_id"]), ("claude", "env-9"))
        # The explicit override pair names both halves itself.
        code, out, _ = self.run_in_env({"AGENT_MANAGER_SESSION_ID": "am-1",
                                        "AGENT_MANAGER_HOST": "codex", "CLAUDECODE": "1"},
                                       "interactive", "session", "start", "--folder", str(self.repo))
        self.assertEqual(code, 0)
        session = json.loads(out)
        self.assertEqual((session["host"], session["host_session_id"]), ("codex", "am-1"))
        # An ambiguous environment is refused rather than guessed at, even
        # with a host flag present.
        code, out, err = self.run_in_env({"CLAUDE_CODE_SESSION_ID": "cs-1",
                                          "CODEX_SESSION_ID": "xs-1", "CLAUDECODE": "1"},
                                         "interactive", "session", "start", "--folder", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("--host-session-id", err)

    def test_session_start_without_an_identity_is_refused(self):
        code, out, err = self.run_cli("interactive", "session", "start", "--folder", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("--host-session-id", err)
        self.assertEqual(out, "")
        # And it enrolled nothing.
        code, out2, _ = self.run_cli("interactive", "session", "status")
        self.assertIsNone(json.loads(out2)["session"])


class CarryOverTests(ContextTestCase):
    """The 2a-review carry-overs Task 2b fixes in context.py."""

    def test_export_appends_only_new_rows_and_recovers_after_damage(self):
        session = self.enroll()
        sid = session["session_id"]
        for index in range(3):
            self.contexts.append_event(sid, {"kind": f"step{index}",
                                             "event_id": f"evt-{index}",
                                             "payload": {"n": index}})
        mirror = self.store.root / "context_events.jsonl"
        lines = mirror.read_text().splitlines()
        self.assertEqual(len(lines), 5)  # session, pointer, three events
        # A no-op export re-reads nothing: the per-mirror cursor lets it
        # append only new rows, so the file does not change at all.
        before = mirror.read_bytes()
        self.contexts.export()
        self.assertEqual(mirror.read_bytes(), before)
        cursor = self.store.meta("context_mirror_cursor")
        self.assertGreater(cursor["event_rowid"], 0)
        self.assertEqual(cursor["mirror_bytes"], len(before))

        # Mirror damage (an externally truncated tail) is detected: the next
        # export reconciles instead of trusting the cursor, restoring the
        # missing line exactly once.
        data = mirror.read_bytes()
        mirror.write_bytes(data[:data.rfind(b"\n", 0, len(data) - 1) + 1])
        self.assertLess(len(mirror.read_text().splitlines()), 5)
        self.contexts.export()
        self.assertEqual(len(mirror.read_text().splitlines()), 5)
        self.assertEqual(mirror.read_bytes(), before)

        # And a later append still lands after recovery.
        self.contexts.append_event(sid, {"kind": "step3", "event_id": "evt-3",
                                         "payload": {"n": 3}})
        self.assertEqual(len(mirror.read_text().splitlines()), 6)
        self.assertEqual(json.loads(mirror.read_text().splitlines()[-1])["event_id"], "evt-3")

    def test_credential_named_subtree_is_redacted_whole(self):
        payload = {"credentials": {"api_token": "sk-live-1", "note": "keep"},
                   "auth": {"nested": ["sk-live-2"]},
                   "tokens": ["a", "b"],
                   "ordinary": {"secret_hint": "x", "name": "ok"}}
        redacted = context.redact_payload(payload)
        # A credential-named key loses its WHOLE value, dict or list alike.
        self.assertEqual(redacted["credentials"], context.REDACTED)
        self.assertEqual(redacted["auth"], context.REDACTED)
        self.assertEqual(redacted["tokens"], context.REDACTED)
        # A non-credential key still walks into its subtree, where the same
        # rule applies to its scalar leaves.
        self.assertEqual(redacted["ordinary"], {"secret_hint": context.REDACTED, "name": "ok"})
        self.assertNotIn("sk-live-1", json.dumps(redacted))
        self.assertNotIn("sk-live-2", json.dumps(redacted))

    def test_credential_assignment_in_text_is_redacted(self):
        redact_text = context.redact_text
        self.assertEqual(
            redact_text("deploy with GITHUB_TOKEN=sk-live-9 and api_key=zzz then stop"),
            "deploy with GITHUB_TOKEN=[redacted] and api_key=[redacted] then stop")
        # Only KEY=value assignments of credential names; ordinary text,
        # URLs and non-credential assignments pass through.
        self.assertEqual(redact_text("see https://x/y and COUNT=3"),
                         "see https://x/y and COUNT=3")
        self.assertEqual(redact_text("plain prose, no assignments"),
                         "plain prose, no assignments")

    def test_concurrent_append_event_race_returns_the_existing_seq(self):
        session = self.enroll()
        sid = session["session_id"]
        second = Store(self.root / "runtime")  # a second real connection
        self.addCleanup(second.db.close)
        contexts2 = ContextStore(second)
        contexts2.append_event(sid, {"kind": "worker_call_started",
                                     "event_id": "settled", "payload": {"a": 1}})

        class RacingConnection:
            """The first connection's view at the exact race window: its
            duplicate check already ran (and found nothing) when the other
            writer's commit lands, so its INSERT hits the unique event_id
            index for real."""

            def __init__(self, db):
                self.db = db
                self.injected = False

            def execute(self, sql, *args):
                result = self.db.execute(sql, *args)
                if not self.injected and sql.startswith(
                        "SELECT seq FROM context_events WHERE event_id=?"):
                    self.injected = True
                    contexts2.append_event(sid, {"kind": "worker_call_started",
                                                 "event_id": "race",
                                                 "payload": {"a": 2}})
                return result

            def __getattr__(self, name):
                return getattr(self.db, name)

            def __enter__(self):
                self.db.__enter__()
                return self

            def __exit__(self, *exc):
                return self.db.__exit__(*exc)

        racing = RacingConnection(self.store.db)
        shim = types.SimpleNamespace(db=racing, root=self.store.root,
                                     meta=self.store.meta, set_meta=self.store.set_meta)
        seq = ContextStore(shim).append_event(sid, {"kind": "worker_call_started",
                                                    "event_id": "race",
                                                    "payload": {"a": 3}})
        self.assertTrue(racing.injected, "the race window really opened")
        self.assertEqual(seq, contexts2.append_event(sid, {"kind": "worker_call_started",
                                                           "event_id": "race"}))
        rows = self.store.db.execute(
            "SELECT seq, payload FROM context_events WHERE event_id='race'").fetchall()
        self.assertEqual(rows, [(2, '{"a": 2}')])  # the winner's row, once

    def test_rebuild_restores_the_active_session_pointer(self):
        first = self.enroll(host_session_id="hs-1")
        second = self.enroll(host_session_id="hs-2")
        self.assertEqual(self.contexts.current_session()["session_id"],
                         second["session_id"])
        with self.store.db:
            self.store.db.execute("DELETE FROM context_events")
            self.store.db.execute("DELETE FROM context_sessions")
            self.store.db.execute("DELETE FROM meta WHERE key=? OR key=?",
                                  (context.ACTIVE_SESSION_META, "context_mirror_cursor"))
        self.assertIsNone(self.contexts.current_session())
        rebuilt = self.contexts.rebuild_from_jsonl()
        self.assertEqual(rebuilt["sessions"], 2)
        self.assertEqual(self.contexts.current_session()["session_id"],
                         second["session_id"])
        # The older session is fully back too, and one idempotent re-enrolment
        # of the current identity changes nothing.
        self.assertEqual(self.contexts.session(first["session_id"])["host_session_id"], "hs-1")
        again = self.contexts.open_session({"host": "claude", "host_session_id": "hs-2"})
        self.assertEqual(again["session_id"], second["session_id"])

    def test_rebuild_restores_the_last_recommended_boundary(self):
        # Task 5 carry-over (6a round): the last recommended boundary id lived
        # only in SQLite meta; like the active-session pointer it now mirrors
        # to the JSONL and rebuild restores it.
        from agent_harness import context_policy
        session = self.enroll()
        sid = session["session_id"]
        contexts = ContextStore(self.store)
        contexts.append_event(sid, {"kind": "host_usage", "event_id": f"{sid}:usage:1",
                                    "source": "codex", "authority": False,
                                    "payload": context_policy.usage_payload(
                                        context_policy.known_usage()
                                        if hasattr(context_policy, "known_usage") else
                                        {"context_tokens": 160000,
                                         "capacity_tokens": {"tokens": 200000,
                                                             "source": "codex:model_context_window"},
                                         "compact_threshold_tokens": None})})
        context.controller_event(self.store, "stage_accepted", subject="job-1:1",
                                 payload={"job_id": "job-1", "stage": 1, "stages": 2})
        meta = self.store.meta(f"context_advised:{sid}")
        self.assertIsNotNone(meta, "the boundary recommendation was recorded")
        self.contexts.export()
        with self.store.db:
            self.store.db.execute("DELETE FROM context_events")
            self.store.db.execute("DELETE FROM context_sessions")
            self.store.db.execute("DELETE FROM meta")
        self.assertIsNone(self.store.meta(f"context_advised:{sid}"))
        rebuilt = self.contexts.rebuild_from_jsonl()
        self.assertGreaterEqual(rebuilt["sessions"], 1)
        restored = self.store.meta(f"context_advised:{sid}")
        self.assertEqual(restored["boundary_event_id"], meta["boundary_event_id"])

    def test_controller_event_failure_is_recorded(self):
        self.enroll()
        with self.store.db:
            self.store.db.execute("DROP TABLE context_events")
        self.assertIsNone(context.controller_event(self.store, "pause", subject="job-9",
                                                   job_id="job-9", payload={"a": 1}))
        kind, data = self.store.db.execute(
            "SELECT kind, data FROM events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(kind, "context_capture_failed")
        self.assertIn("context_events", json.loads(data)["error"])
        # The controller operation itself never failed, and the schema comes
        # back: the next capture works again (and reconciles by event id).
        self.contexts.ensure_schema()
        self.assertEqual(context.controller_event(self.store, "pause", subject="job-9"), 1)
        self.assertEqual(context.controller_event(self.store, "pause", subject="job-9"), 1)


if __name__ == "__main__":
    unittest.main()
