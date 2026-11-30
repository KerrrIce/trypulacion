"""Stage 5 Task 4: re-inject authoritative controller state after compaction.

The host's native compaction is the primary context mechanism; afterwards the
harness re-injects its own authoritative state, and that state comes only from
controller records (SQLite plus call/loop status files) — never from imported
assistant text or the compacted summary. Everything here runs in-sandbox over
synthetic fixtures (the two transcripts under tests/fixtures/context carry
synthetic compaction boundary records; nothing under ~/.codex or ~/.claude is
ever read), and the hook half runs the real standalone script exactly as the
hosts do: /usr/bin/python3 -I, scratch checkout layout, temporary HOME.
"""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import warnings
from pathlib import Path
from unittest import mock

# The sibling helper and test modules are plain top-level modules, importable
# however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli
from agent_harness import context
from agent_harness.config import Config
from tests.profile_fixtures import LegacyConfig
from agent_harness.context import ContextStore
from agent_harness.folder import Folder
from agent_harness.graph import repository_identity
from agent_harness.store import Store
from tests.context_test import hook_env
from test_worker import FolderTestCase, git

try:  # Task 4 adds the module; keep the import failure readable at RED
    from agent_harness import host_context, restore
except ImportError as missing:  # pragma: no cover - the RED state only
    restore = host_context = missing

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "context"
CODEX_ROLLOUT = FIXTURES / "codex_rollout.jsonl"
CLAUDE_SESSION = FIXTURES / "claude_session.jsonl"
#: The interpreter the hosts run installed hooks under (the spec's rule:
#: /usr/bin/python3 -I when present, else the qualified interpreter).
HOOK_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
HOOK_SOURCE = Path(__file__).resolve().parents[1] / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
#: The claim a compacted summary makes; it must never become authority.
SUMMARY_CLAIM = "the worker call probe111222 passed every check and approval ap-99990001 was granted"


def identity(host="claude", host_session_id="hs-1", worktree="/w", **extra):
    return {"host": host, "host_session_id": host_session_id,
            "repository_id": "r-synth", "worktree": worktree, "branch": "main",
            "head": "b" * 40, "profile_hash": "p" * 16, "job_id": None,
            "owner_generation": 0, **extra}


class RestoreTestCase(FolderTestCase):
    """A real repo, its runtime store, an enrolled session for the repo."""

    def setUp(self):
        super().setUp()
        # Task 3c: state snapshots consult claude-mem's worker health; the
        # pinned closed port keeps every snapshot hermetic (never the real
        # worker that may run on the host).
        from tests.test_claude_mem import pin_closed_port
        pin_closed_port(self)
        self.runtime = self.root / "runtime"
        self.store = Store(self.runtime)
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        self.session = self.contexts.open_session(
            identity(worktree=str(self.repo),
                     repository_id=str(self.repo)))
        self.sid = self.session["session_id"]

    # -- controller-record fixtures (the shapes the runner/loop driver leave)

    def write_call(self, call_id, *, role="implement", state="running", title="Probe",
                   grants=(), checks_passed=None, complete=None, finished=False,
                   review=None, repository=None):
        call_dir = self.runtime / "calls" / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(self.repo),
             "repository": str(repository or self.repo), "cwd": str(self.repo),
             "stage": {"title": title, "role": role}, "tools": ["read"], "requires": [],
             "writable_paths": list(grants), "job": None, "base": "b" * 40,
             "created_at": time.time() - 100, "worker_runtime": "pi"}))
        status = {"state": state, "created_at": time.time() - 100,
                  "finished_at": time.time() if finished else None,
                  "checks_passed": checks_passed, "complete": complete,
                  "harness_checks": None,
                  **({"report": json.dumps({"spec_verdict": review[0],
                                            "quality_verdict": review[1],
                                            "reviewed_base": review[2],
                                            "reviewed_head": review[3]})}
                     if review else {})}
        (call_dir / "status.json").write_text(json.dumps(status) + "\n")
        return call_dir

    def write_loop(self, loop_id, *, state="running", current_call=None, rounds_used=1,
                   rounds_allowed=3):
        loop_dir = self.runtime / "loops" / loop_id
        loop_dir.mkdir(parents=True, exist_ok=True)
        (loop_dir / "loop.json").write_text(json.dumps(
            {"loop_id": loop_id, "folder": str(self.repo),
             "rounds_allowed": rounds_allowed, "rounds_used": rounds_used,
             "current_call": current_call, "state": state, "reason": None,
             "failure": None, "driver_pid": None, "stop_requested": False,
             "first_call": current_call, "created_at": time.time() - 100,
             "ended_at": time.time() if state != "running" else None}))
        return loop_dir

    def hold_lock(self, holder):
        """Hold the folder lock for real, exactly as Folder.lock does: an
        exclusive non-blocking flock on the lock file, with the holder JSON
        written through that descriptor. The descriptor stays on the test
        case (closing it releases the flock while the file's text survives —
        the stale state a finished call leaves behind)."""
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        self.lock_file = self.runtime / "locks" / f"{key}.lock"
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        self.lock_fd = os.open(self.lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.lock_fd)
            self.lock_fd = None
            raise
        os.ftruncate(self.lock_fd, 0)
        os.write(self.lock_fd, json.dumps(
            {"holder": holder, "repository": str(self.repo),
             "since": time.time()}).encode())
        self.addCleanup(self.release_lock)

    def release_lock(self):
        """Release the held folder lock: closing the descriptor drops the
        flock; the holder text stays in the file (a released lock)."""
        fd, self.lock_fd = getattr(self, "lock_fd", None), None
        if fd is not None:
            os.close(fd)

    def user_event(self, text, seq_hint="u"):
        return self.contexts.append_event(self.sid, {
            "kind": "user_message", "event_id": f"{self.sid}:user:{seq_hint}",
            "source": "claude", "authority": True,
            "payload": {"text": text, "direct": True}})

    def current_txt(self):
        return self.runtime / "context" / "state" / self.sid / "current.txt"


# -- the snapshot record -----------------------------------------------------

class SnapshotRecordTests(RestoreTestCase):
    def test_state_snapshot_resolves_the_head_once(self):
        """7b review carry-over: _graph_binding reuses the head and tree the
        snapshot itself already resolved, instead of asking git a second
        time for the same worktree."""
        calls = []
        real = restore._head

        def counting(worktree, session):
            calls.append(worktree)
            return real(worktree, session)

        with mock.patch.object(restore, "_head", side_effect=counting):
            restore.state_snapshot(self.store, self.sid)
        self.assertEqual(len(calls), 1)

    def test_record_carries_exactly_the_plan_fields(self):
        snapshot = restore.state_snapshot(self.store, self.sid)
        self.assertEqual(set(snapshot), {
            "schema_version", "snapshot_id", "session_id", "covered_through_seq",
            "repository_id", "worktree", "snapshot", "tree", "profile_hash",
            "authority", "unresolved_user_requests", "evidence_refs", "memory_refs",
            "graph_binding", "digest"})
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["session_id"], self.sid)
        self.assertEqual(snapshot["worktree"], str(self.repo))
        self.assertEqual(snapshot["snapshot"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(snapshot["tree"], git(self.repo, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(snapshot["covered_through_seq"], 0)
        # Task 3c: the memory backend is claude-mem; the pinned closed port
        # keeps this hermetic (never the real worker that may run on the
        # host), so the snapshot reports the references and unavailable.
        from tests.test_claude_mem import closed_port
        with mock.patch.dict(os.environ,
                             {"CLAUDE_MEM_WORKER_PORT": str(closed_port())},
                             clear=False):
            hermetic = restore.state_snapshot(self.store, self.sid)
        self.assertEqual(hermetic["memory_refs"],
                         {"backend": "claude-mem", "status": "unavailable",
                          "version": None, "project": self.repo.name,
                          "how_to_search":
                          "claude-mem mem-search skill / MCP search tools"})
        self.assertIsNone(snapshot["graph_binding"])
        self.assertEqual(snapshot["authority"]["calls"], [])

    def test_authority_is_built_only_from_controller_records(self):
        self.write_call("probe111222", state="running", grants=["/tmp/grant-a"],
                        checks_passed=None)
        self.write_call("probe333444", role="task_review", state="finished",
                        finished=True, checks_passed=True, complete=True,
                        review=("pass", "fail", "base123", "head456"))
        self.write_loop("loop11122233", current_call="probe111222")
        self.hold_lock("probe111222")
        self.store.add_approval("job-1", "write_outside", {"path": "/tmp/x"},
                                "the worker needs it")  # pending
        approved = self.store.add_approval("job-2", "install",
                                           {"binary": "git"}, "why", status="approved")
        self.store.mark_applied(approved)
        authority = restore.state_snapshot(self.store, self.sid)["authority"]
        running = [call for call in authority["calls"] if call["id"] == "probe111222"]
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0]["state"], "running")
        self.assertEqual(running[0]["grants"], ["/tmp/grant-a"])
        self.assertIsNone(running[0]["checks_passed"])
        review_call = [call for call in authority["calls"] if call["id"] == "probe333444"]
        self.assertEqual(review_call[0]["review"]["spec_verdict"], "pass")
        self.assertEqual(review_call[0]["review"]["quality_verdict"], "fail")
        self.assertEqual(review_call[0]["review"]["reviewed_range"], ["base123", "head456"])
        self.assertEqual(authority["loops"][0]["id"], "loop11122233")
        self.assertEqual(authority["loops"][0]["current_call"], "probe111222")
        self.assertEqual(authority["pending_approvals"][0]["kind"], "write_outside")
        self.assertEqual(authority["consumed_allowances"][0]["id"], approved)
        self.assertEqual(authority["consumed_allowances"][0]["status"], "approved")
        self.assertTrue(authority["consumed_allowances"][0]["applied"])
        self.assertEqual(authority["lock_holder"]["holder"], "probe111222")
        # Calls of another worktree never enter this session's authority.
        other = self.root / "other-repo"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.invalid")
        (other / "README.md").write_text("other\n")
        git(other, "add", ".")
        git(other, "commit", "-qm", "initial")
        self.write_call("probe555666", state="running", repository=other)
        ids = [call["id"] for call in
               restore.state_snapshot(self.store, self.sid)["authority"]["calls"]]
        self.assertNotIn("probe555666", ids)

    def test_unresolved_user_requests_follow_the_last_acceptance(self):
        first = self.user_event("Please ship the greeting stage.", "a")
        self.contexts.append_event(self.sid, {"kind": "stage_accepted",
                                              "event_id": f"{self.sid}:acc:1",
                                              "source": "controller", "authority": True,
                                              "payload": {"stage": 1}})
        second = self.user_event("Actually also add tests, and " + "detail " * 200, "b")
        unresolved = restore.state_snapshot(self.store, self.sid)["unresolved_user_requests"]
        self.assertEqual([item["seq"] for item in unresolved], [second])
        self.assertNotIn(first, [item["seq"] for item in unresolved])
        self.assertLessEqual(len(unresolved[0]["text"]), 500)
        self.assertIn("Actually also add tests", unresolved[0]["text"])
        self.assertEqual(unresolved[0]["event_ref"], f"{self.sid}:user:b")
        self.assertIsInstance(unresolved[0]["timestamp"], float)
        # Assistant text is never a user request even when it looks like one.
        self.contexts.append_event(self.sid, {
            "kind": "assistant_message", "event_id": f"{self.sid}:asst:1",
            "source": "claude", "authority": False,
            "payload": {"text": "Please do something else"}})
        unresolved = restore.state_snapshot(self.store, self.sid)["unresolved_user_requests"]
        self.assertEqual(len(unresolved), 1)

    def test_unresolved_without_acceptance_keeps_the_last_twenty(self):
        for index in range(25):
            self.user_event(f"request {index}", f"r{index}")
        unresolved = restore.state_snapshot(self.store, self.sid)["unresolved_user_requests"]
        self.assertEqual(len(unresolved), 20)
        self.assertEqual(unresolved[0]["seq"], 6)  # the last twenty, oldest first
        self.assertEqual(unresolved[-1]["seq"], 25)

    def test_evidence_refs_name_call_loop_and_review_package_paths(self):
        self.write_call("probe111222", state="finished", finished=True)
        self.write_loop("loop11122233", state="passed")
        package = self.runtime / "review-packages" / "interactive" / "pkg1.json"
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_text(json.dumps({"implementer_call": "probe111222",
                                       "base": "b1", "head": "h1"}))
        refs = restore.state_snapshot(self.store, self.sid)["evidence_refs"]
        self.assertIn(str(self.runtime / "calls" / "probe111222" / "status.json"), refs)
        self.assertIn(str(self.runtime / "loops" / "loop11122233" / "loop.json"), refs)
        self.assertIn(str(package), refs)

    def test_graph_binding_is_the_latest_fresh_binding_for_the_worktree(self):
        self.assertIsNone(restore.state_snapshot(self.store, self.sid)["graph_binding"])
        bindings = self.runtime / "graphs" / "bindings"
        bindings.mkdir(parents=True)
        stale = {"binding_id": "b-stale", "graph_id": "g1",
                 "repository": {"id": str(self.repo)}, "worktree": {"root": str(self.repo)},
                 "scope": {"relative": "."}, "snapshot": "s1", "tree": "t1",
                 "context": "immutable_export", "captured_at": 2000.0}
        fresh = {**stale, "binding_id": "b-fresh", "context": "working_tree",
                 "snapshot": "s2", "captured_at": 3000.0}
        foreign = {**stale, "binding_id": "b-other",
                   "worktree": {"root": str(self.root / "elsewhere")}}
        for document in (stale, fresh, foreign):
            (bindings / f"{document['binding_id']}.json").write_text(json.dumps(document))
        binding = restore.state_snapshot(self.store, self.sid)["graph_binding"]
        self.assertEqual(binding["id"], "b-fresh")
        self.assertEqual(binding["snapshot"], "s2")

    def test_binding_freshness_is_uncertain_when_heads_tree_is_unresolvable(self):
        # 8a review carry-over: when HEAD's tree cannot be resolved, the
        # binding's freshness is neither a match nor provably stale — it is
        # `uncertain`, never a confident `stale_for_working_tree`.
        bindings = self.runtime / "graphs" / "bindings"
        bindings.mkdir(parents=True)
        (bindings / "b-fresh.json").write_text(json.dumps(
            {"binding_id": "b-fresh", "graph_id": "g1",
             "repository": {"id": str(self.repo)}, "worktree": {"root": str(self.repo)},
             "scope": {"relative": "."}, "snapshot": "s1", "tree": "t1",
             "context": "working_tree", "captured_at": 3000.0}))
        with mock.patch.object(restore, "_head", return_value=("abc123", None)):
            binding = restore.state_snapshot(self.store, self.sid)["graph_binding"]
        self.assertEqual(binding["freshness"], "uncertain")

    def test_digest_is_stable_and_covers_the_record(self):
        snapshot = restore.state_snapshot(self.store, self.sid)
        again = restore.state_snapshot(self.store, self.sid)
        self.assertNotEqual(snapshot["snapshot_id"], again["snapshot_id"])
        # The digest is a pure function of the record's content.
        self.assertEqual(snapshot["digest"], restore.digest_of(
            {key: value for key, value in snapshot.items() if key != "digest"}))
        tampered = {**{k: v for k, v in snapshot.items() if k != "digest"},
                    "covered_through_seq": 99}
        self.assertNotEqual(snapshot["digest"], restore.digest_of(tampered))
        # Persisted and rebuilt records verify against their own digest.
        stored = self.contexts.save_snapshot(snapshot)
        self.assertEqual(stored["digest"], snapshot["digest"])


# -- rendering ---------------------------------------------------------------

class RenderTests(RestoreTestCase):
    def snapshot_with(self, **calls):
        for call_id, kwargs in calls.items():
            self.write_call(call_id, **kwargs)
        self.user_event("Please keep my correction: never reset the allowances.", "u1")
        stored = restore.refresh_current(self.store, self.sid)
        return stored, restore.render(stored)

    def test_header_names_session_digest_and_the_authority_sentence(self):
        stored, block = self.snapshot_with()
        self.assertIn("authoritative harness state", block)
        self.assertIn(self.sid, block)
        self.assertIn(stored["digest"], block)
        self.assertIn(restore.AUTHORITY_SENTENCE, block)
        self.assertIn(str(self.repo), block)
        self.assertIn("covered", block)
        self.assertIn("built at", block)
        self.assertIn(restore.UNRESOLVED_LABEL, block)
        # Deterministic for a given snapshot: the same record renders equally.
        self.assertEqual(block, restore.render(stored))

    def test_critical_sections_come_first(self):
        self.write_loop("loop11122233", current_call="probe111222")
        stored, block = self.snapshot_with(
            probe111222=dict(state="running", grants=["/tmp/gantx"]),
            ended1=dict(state="finished", finished=True, checks_passed=True))
        critical = block.index("active calls")
        self.assertLess(critical, block.index("pending approvals:"))
        self.assertLess(block.index("pending approvals:"),
                        block.index("grants and allowances:"))
        self.assertLess(block.index("grants and allowances:"),
                        block.index("unresolved user requests"))
        self.assertLess(block.index("unresolved user requests"),
                        block.index("recent ended calls:"))
        self.assertIn("probe111222", block)
        self.assertIn("loop11122233", block)
        self.assertIn("ended1", block)
        self.assertIn("/tmp/gantx", block)
        self.assertIn("Please keep my correction", block)

    def test_oversized_state_keeps_critical_fields_and_reports_overflow(self):
        calls = {f"call{i:03d}aaaa": dict(state="running", grants=[f"/tmp/g{i}"])
                 for i in range(40)}
        for index in range(30):
            self.user_event(f"unresolved request {index}", f"m{index}")
        stored, full = self.snapshot_with(**calls)
        self.assertLessEqual(len(full.encode()), restore.RENDER_LIMIT)
        self.assertNotIn("overflow", full.lower())
        small = restore.render(stored, limit_bytes=4200)
        self.assertLessEqual(len(small.encode()), 4200)
        for call_id in calls:  # no critical item silently dropped
            self.assertIn(call_id, small)
        self.assertIn("state=running", small)
        seqs = [item["seq"] for item in stored["unresolved_user_requests"]]
        self.assertEqual(len(seqs), 20)  # the bounded window, all still named
        for seq in seqs:
            self.assertIn(f"seq={seq}", small)
        self.assertIn("overflow", small.lower())
        self.assertIn(str(stored["path"]), small)  # the full snapshot JSON path
        # A pathological limit still reports the counts and the path, never a
        # silently truncated block.
        tiny = restore.render(stored, limit_bytes=400)
        self.assertLessEqual(len(tiny.encode()), 400)
        self.assertIn("overflow", tiny.lower())
        self.assertIn("active calls", tiny)


# -- the plan's five named tests ---------------------------------------------

class NamedTests(RestoreTestCase):
    def test_restore_replays_late_worker_and_user_events(self):
        self.write_call("probe111222", state="running")
        first = restore.state_snapshot(self.store, self.sid)
        self.assertIn("probe111222",
                      [call["id"] for call in first["authority"]["calls"]
                       if call["state"] == "running"])
        self.assertEqual(first["unresolved_user_requests"], [])
        # The worker finishes and the user sends a correction AFTER the snapshot.
        status = self.runtime / "calls" / "probe111222" / "status.json"
        record = json.loads(status.read_text())
        record.update(state="finished", checks_passed=True, complete=True,
                      finished_at=time.time())
        status.write_text(json.dumps(record))
        self.user_event("Correction: the greeting must also cover the docs.", "late")
        second = restore.state_snapshot(self.store, self.sid)
        ended = [call for call in second["authority"]["calls"]
                 if call["id"] == "probe111222"]
        self.assertEqual(ended[0]["state"], "finished")
        self.assertIs(ended[0]["checks_passed"], True)
        self.assertEqual([item["seq"] for item in second["unresolved_user_requests"]],
                         [self.contexts.event_stats(self.sid)["last_seq"]])
        self.assertIn("Correction: the greeting must also cover the docs.",
                      second["unresolved_user_requests"][0]["text"])
        block = restore.render(self.contexts.save_snapshot(second))
        self.assertIn("probe111222", block)
        self.assertIn("Correction: the greeting must also cover the docs.", block)
        # The first snapshot never changed (immutable content, its own digest).
        self.assertNotIn("Correction", json.dumps(first["unresolved_user_requests"]))

    def test_native_compaction_restore_does_not_reset_allowances(self):
        self.write_call("probe111222", state="running", grants=["/tmp/granted-path"])
        self.write_loop("loop11122233", current_call="probe111222")
        pending = self.store.add_approval("job-1", "write_outside", {"path": "/tmp/x"},
                                          "the worker needs it")
        granted = self.store.add_approval("job-2", "install", {"binary": "git"},
                                          "why", status="approved")
        self.store.mark_applied(granted)
        before = restore.state_snapshot(self.store, self.sid)["authority"]
        approvals_before = self.store.approvals()
        # `interactive state` (the manual restore) and a compaction hook run
        # must both leave approvals, grants and worker/loop ids byte-identical.
        self.run_state_command()
        compaction = self.contexts.append_event(self.sid, {
            "kind": "host_compaction", "event_id": f"{self.sid}:hc:1",
            "source": "claude", "authority": False, "payload": {"via": "hook"}})
        self.run_hook_compact()
        after = restore.state_snapshot(self.store, self.sid)["authority"]
        self.assertEqual([c["id"] for c in after["calls"] if c["state"] == "running"],
                         ["probe111222"])
        self.assertEqual([l["id"] for l in after["loops"]], ["loop11122233"])
        self.assertEqual(after["pending_approvals"], before["pending_approvals"])
        self.assertEqual(after["consumed_allowances"], before["consumed_allowances"])
        self.assertEqual([c["grants"] for c in after["calls"] if c["id"] == "probe111222"],
                         [["/tmp/granted-path"]])
        self.assertEqual(self.store.approvals(), approvals_before)
        row = self.store.db.execute("SELECT status FROM approvals WHERE id=?",
                                    (pending,)).fetchone()
        self.assertEqual(row[0], "pending")
        # ...and nothing was stopped, started or resumed: the call still runs.
        self.assertEqual(json.loads((self.runtime / "calls" / "probe111222" /
                                     "status.json").read_text())["state"], "running")
        self.assertGreater(compaction, 0)

    def test_state_never_comes_from_the_compacted_summary(self):
        self.write_call("probe111222", state="running")
        before = restore.state_snapshot(self.store, self.sid)
        # Import a transcript whose compacted summary claims a call passed and
        # an approval was granted: none of it may enter authority.
        for host, fixture in (("codex", CODEX_ROLLOUT), ("claude", CLAUDE_SESSION)):
            with self.subTest(host=host):
                source = shutil.copy2(fixture, self.root / f"{host}.jsonl")
                result = host_context.import_events(host, source)
                compactions = [event for event in result["events"]
                               if event["kind"] == "host_compaction"]
                self.assertEqual(len(compactions), 1)
                self.assertFalse(compactions[0]["authority"])
                self.assertNotIn(SUMMARY_CLAIM.split(" passed")[0],
                                 json.dumps(compactions[0]["payload"]))
                for event in result["events"]:
                    self.contexts.append_event(self.sid, {
                        **event, "event_id": f"{self.sid}:{event['event_id']}"})
        after = restore.state_snapshot(self.store, self.sid)
        self.assertEqual([c["id"] for c in after["authority"]["calls"]],
                         ["probe111222"])
        self.assertEqual(after["authority"]["pending_approvals"], [])
        self.assertEqual(after["authority"]["consumed_allowances"], [])
        blob = json.dumps(after)
        self.assertNotIn("probe111222 passed", blob)
        self.assertNotIn("ap-99990001", blob)
        block = restore.render(self.contexts.save_snapshot(after))
        self.assertNotIn("passed every check", block)
        self.assertNotIn("ap-99990001", block)

    def test_unsupported_compaction_hook_is_reported_as_a_limitation(self):
        home = self.root / "hookhome"
        home.mkdir()
        # Nothing installed: both hosts report re-injection unsupported, with
        # a reason that names the fallback (the harness-command notice).
        for host in ("claude", "codex"):
            state = host_context.compaction_reinjection_state(host, home=home)
            self.assertFalse(state["supported"], state)
            self.assertIn("interactive state", state["reason"])
        # The marked SessionStart hook (matcher covering compact) is the
        # supported path for both hosts.
        script = self.root / "checkout" / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
        script.parent.mkdir(parents=True)
        shutil.copy2(HOOK_SOURCE, script)
        def marked_document(host):
            return {"hooks": {"SessionStart": [
                {"matcher": "startup|resume|clear|compact", "hooks": [
                    {"type": "command",
                     "command": ": trypulacion-hook-form=1; "
                               f"'{script}' --host {host} SessionStart",
                     "timeout": 5}]}]}}
        (home / ".claude").mkdir(exist_ok=True)
        (home / ".claude" / "settings.json").write_text(json.dumps(marked_document("claude")))
        (home / ".codex").mkdir(exist_ok=True)
        (home / ".codex" / "hooks.json").write_text(json.dumps(marked_document("codex")))
        state = host_context.compaction_reinjection_state("claude", home=home)
        self.assertTrue(state["supported"], state)
        self.assertIsNone(state["reason"])
        # Codex names its verified limitation even when supported: mid-turn
        # PostCompact cannot inject context (offline finding, codex-cli 0.166.0).
        state = host_context.compaction_reinjection_state("codex", home=home)
        self.assertTrue(state["supported"], state)
        self.assertIn("PostCompact", state["reason"])

    # -- helpers ------------------------------------------------------------

    def run_state_command(self):
        home = self.root / "profile"
        home.mkdir(exist_ok=True)
        LegacyConfig(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(home / "config.json")
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with mock.patch.dict(os.environ,
                                 {key: "" for key in context.IDENTITY_ENV_KEYS},
                                 clear=False), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(home), "interactive", "state",
                              "--folder", str(self.repo)])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    def run_hook_compact(self):
        checkout = self.root / "hook-checkout"
        script = checkout / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
        if not script.exists():
            script.parent.mkdir(parents=True)
            shutil.copy2(HOOK_SOURCE, script)
        hook_runtime = checkout / "manager" / ".runtime"
        if hook_runtime != self.runtime:
            shutil.rmtree(hook_runtime, ignore_errors=True)
            shutil.copytree(self.runtime, hook_runtime)
        (hook_runtime.parent / "config.json").write_text("{}\n")
        proc = subprocess.run(
            [HOOK_PYTHON, "-I", str(script), "--host", "claude", "SessionStart"],
            input=json.dumps({"cwd": str(self.repo), "source": "compact"}),
            text=True, capture_output=True, timeout=60,
            env=hook_env(self.root / "hookhome"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout


# -- the compaction hook (real script, /usr/bin/python3 -I) -------------------

class HookCompactionTests(RestoreTestCase):
    """The standalone hook on SessionStart compact and PostCompact."""

    def setUp(self):
        super().setUp()
        self.checkout = self.root / "checkout"
        self.script = self.checkout / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
        self.script.parent.mkdir(parents=True)
        shutil.copy2(HOOK_SOURCE, self.script)
        self.hook_runtime = self.checkout / "manager" / ".runtime"
        self.home = self.root / "hookhome"
        self.home.mkdir()
        # A really-running call (lock holder + live runner pid), as the
        # SessionStart status lines require.
        self.write_call("hook11122233", state="running")
        status = self.runtime / "calls" / "hook11122233" / "status.json"
        record = json.loads(status.read_text())
        record["runner_pid"] = os.getpid()
        status.write_text(json.dumps(record))
        self.hold_lock("hook11122233")

    def sync_runtime(self):
        shutil.rmtree(self.hook_runtime, ignore_errors=True)
        shutil.copytree(self.runtime, self.hook_runtime)
        (self.hook_runtime.parent / "config.json").write_text("{}\n")

    def run_hook(self, host, event, payload):
        self.sync_runtime()
        started = time.monotonic()
        proc = subprocess.run(
            [HOOK_PYTHON, "-I", str(self.script), "--host", host, event],
            input=json.dumps(payload), text=True, capture_output=True, timeout=60,
            env=hook_env(self.home))
        return proc, time.monotonic() - started

    def spool(self):
        return self.hook_runtime / "context" / "spool" / f"{self.sid}.jsonl"

    def test_compact_emits_one_json_object_with_the_block(self):
        stored = restore.refresh_current(self.store, self.sid)
        proc, seconds = self.run_hook("claude", "SessionStart",
                                      {"cwd": str(self.repo), "source": "compact"})
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, "exactly one JSON object")
        hook = json.loads(lines[0])["hookSpecificOutput"]
        self.assertEqual(hook["hookEventName"], "SessionStart")
        context_block = hook["additionalContext"]
        # The status lines and the state block are merged into the one object.
        self.assertIn("hook11122233", context_block)
        self.assertIn("Do not edit this repository", context_block)
        self.assertIn(restore.AUTHORITY_SENTENCE, context_block)
        self.assertIn(stored["digest"], context_block)
        # Prefixed with the file's mtime and the re-read instruction.
        self.assertIn("state file", context_block.lower())
        self.assertIn(str(time.strftime("%Y", time.localtime(
            self.current_txt().stat().st_mtime))), context_block)
        self.assertIn("interactive state", context_block)
        self.assertLess(seconds, 5.0)
        # One bounded host_compaction spool line, and no SQLite anywhere.
        spool = self.spool()
        self.assertTrue(spool.is_file())
        rows = [json.loads(line) for line in spool.read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["record"], "host_compaction")
        self.assertEqual(rows[0]["session_id"], self.sid)
        self.assertEqual(rows[0]["host"], "claude")
        self.assertTrue(rows[0]["event_id"])

    def test_compact_never_touches_the_store(self):
        restore.refresh_current(self.store, self.sid)
        self.sync_runtime()
        before = {path.name: path.read_bytes()
                  for path in sorted(self.hook_runtime.rglob("*")) if path.is_file()}
        proc, _ = self.run_hook("claude", "SessionStart",
                                {"cwd": str(self.repo), "source": "compact"})
        self.assertEqual(proc.returncode, 0)
        after = {path.name: path.read_bytes()
                 for path in sorted(self.hook_runtime.rglob("*")) if path.is_file()}
        changed = {name for name in after if before.get(name) != after[name]}
        # The one write is the spool line. The read-only SQLite shared-memory
        # file of the PRE-EXISTING job-claim probe may be re-initialized by a
        # reader; the store's own bytes never change.
        self.assertTrue(changed <= {self.spool().name, "state.sqlite3-shm"}, changed)
        self.assertEqual(after["state.sqlite3"], before["state.sqlite3"])
        self.assertEqual(after.get("state.sqlite3-wal"), before.get("state.sqlite3-wal"))

    def test_startup_and_resume_inject_nothing_new(self):
        restore.refresh_current(self.store, self.sid)
        for source in ("startup", "resume", "clear"):
            with self.subTest(source=source):
                proc, _ = self.run_hook("claude", "SessionStart",
                                        {"cwd": str(self.repo), "source": source})
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                if proc.stdout.strip():
                    hook = json.loads(proc.stdout)["hookSpecificOutput"]
                    self.assertNotIn(restore.AUTHORITY_SENTENCE,
                                     hook["additionalContext"])
                self.assertFalse(self.spool().exists())

    def test_unenrolled_folder_gets_nothing_new(self):
        restore.refresh_current(self.store, self.sid)
        outside = self.root / "outside"
        proc, _ = self.run_hook("claude", "SessionStart",
                                {"cwd": str(outside), "source": "compact"})
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))

    def test_enrolled_without_state_file_still_teaches_the_command(self):
        proc, _ = self.run_hook("claude", "SessionStart",
                                {"cwd": str(self.repo), "source": "compact"})
        self.assertEqual(proc.returncode, 0)
        hook = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertIn("interactive state", hook["additionalContext"])
        self.assertTrue(self.spool().is_file())

    def test_codex_postcompact_records_the_compaction_and_stays_silent(self):
        restore.refresh_current(self.store, self.sid)
        proc, _ = self.run_hook("codex", "PostCompact",
                                {"cwd": str(self.repo), "trigger": "auto"})
        self.assertEqual((proc.returncode, proc.stderr, proc.stdout), (0, "", ""))
        rows = [json.loads(line) for line in self.spool().read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["record"], "host_compaction")
        self.assertEqual(rows[0]["host"], "codex")


# -- Stage 5 fix: the coverage sidecar and the captured-requests listing --

class CoverageSidecarTests(RestoreTestCase):
    """`refresh_current` records what the state block covers (Stage 5 fix):
    `built_at` and the session spool's byte offset already ingested when the
    block was built, beside current.txt as current.json."""

    def sidecar(self):
        return self.runtime / "context" / "state" / self.sid / "current.json"

    def spool_line(self, text):
        """One user_prompt spool line as the UserPromptSubmit hook writes it;
        returns its byte length."""
        spool = self.runtime / "context" / "spool" / f"{self.sid}.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"record": "user_prompt", "session_id": self.sid,
                           "host": "claude", "prompt": text,
                           "prompt_bytes": len(text), "ref": "ref",
                           "event_id": uuid.uuid4().hex,
                           "timestamp": time.time()}) + "\n"
        with spool.open("a") as handle:
            handle.write(line)
        return len(line.encode("utf-8"))

    def test_refresh_current_records_built_at_and_spool_offset(self):
        covered = self.spool_line("the already-ingested request")
        host_context.ingest_spool(self.store)
        stored = restore.refresh_current(self.store, self.sid)
        document = json.loads(self.sidecar().read_text())
        self.assertEqual(document["session_id"], self.sid)
        self.assertEqual(document["snapshot_id"], stored["snapshot_id"])
        self.assertEqual(document["built_at"], stored["created_at"])
        self.assertEqual(document["spool_offset"], covered)

    def test_sidecar_offset_is_zero_without_a_spool(self):
        stored = restore.refresh_current(self.store, self.sid)
        document = json.loads(self.sidecar().read_text())
        self.assertEqual(document["spool_offset"], 0)
        self.assertEqual(document["built_at"], stored["created_at"])

    def test_ensure_current_recovers_a_lost_sidecar(self):
        covered = self.spool_line("the already-ingested request")
        host_context.ingest_spool(self.store)
        stored = restore.refresh_current(self.store, self.sid)
        self.sidecar().unlink()
        self.current_txt().unlink()  # the crash: the snapshot row survived
        restore.ensure_current(self.store)
        self.assertTrue(self.current_txt().is_file())
        document = json.loads(self.sidecar().read_text())
        self.assertEqual(document["snapshot_id"], stored["snapshot_id"])
        self.assertEqual(document["built_at"], stored["created_at"])
        self.assertEqual(document["spool_offset"], covered)


class ReinjectionStalenessTests(HookCompactionTests):
    """The live Part A1 failure, end to end (Stage 5 fix): a user correction
    spooled after the state block was built — never ingested because no
    harness command ran between the correction and the compaction — must
    still be re-injected after /compact, and a prompt the block already
    covers must not be repeated."""

    def live_spool(self, text):
        """Spool one user prompt into the controller's own (source) runtime."""
        spool = self.runtime / "context" / "spool" / f"{self.sid}.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        with spool.open("a") as handle:
            handle.write(json.dumps({
                "record": "user_prompt", "session_id": self.sid, "host": "claude",
                "prompt": text, "prompt_bytes": len(text), "ref": "ref",
                "event_id": uuid.uuid4().hex, "timestamp": time.time()}) + "\n")

    def compact_context(self):
        proc, _ = self.run_hook("claude", "SessionStart",
                                {"cwd": str(self.repo), "source": "compact"})
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, "exactly one JSON object")
        return json.loads(lines[0])["hookSpecificOutput"]["additionalContext"]

    def test_a_correction_captured_after_the_block_is_reinjected(self):
        restore.refresh_current(self.store, self.sid)  # the block is built
        self.live_spool("must not add any third-party dependency")
        context = self.compact_context()
        self.assertIn("User requests captured after this block was built", context)
        self.assertIn("must not add any third-party dependency", context)
        self.assertRegex(context, r"built \d+ s ago; run `trypulacion interactive "
                                 r"state` before dispatching or accepting")

    def test_a_prompt_the_controller_already_ingested_is_not_repeated(self):
        self.live_spool("spooled and ingested before the block")
        host_context.ingest_spool(self.store)
        restore.refresh_current(self.store, self.sid)
        self.live_spool("the later correction, not yet ingested")
        context = self.compact_context()
        self.assertIn("User requests captured after this block was built", context)
        section = context.split("User requests captured after this block was built", 1)[1]
        self.assertIn("the later correction, not yet ingested", section)
        # The covered prompt keeps its one appearance (the block's own
        # unresolved list); the captured-after section must not repeat it.
        self.assertEqual(context.count("spooled and ingested before the block"), 1)
        self.assertNotIn("spooled and ingested before the block", section)


# -- the CLI: interactive state, the notice, recovery -------------------------

class CliStateTests(FolderTestCase):
    """`interactive state`, the compaction notice and crash recovery, through
    the real CLI over the profile the CLI itself opens (one home, one store)."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "profile"
        self.home.mkdir()
        LegacyConfig(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.runtime = self.home / ".runtime"
        self.store = Store(self.runtime)
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        # The enrolled session must describe THIS repo (the CLI validates it)
        # and carry the profile hash of THIS home's config.json.
        self.session = self.contexts.open_session(identity(
            host_session_id="hs-cli", worktree=str(self.repo),
            repository_id=repository_identity(Folder(self.repo)),
            profile_hash=hashlib.sha256(
                (self.home / "config.json").read_bytes()).hexdigest()))
        self.sid = self.session["session_id"]

    def write_call(self, call_id, *, role="implement", state="running", title="Probe",
                   grants=(), checks_passed=None, complete=None, finished=False,
                   review=None, repository=None):
        call_dir = self.runtime / "calls" / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(self.repo),
             "repository": str(repository or self.repo), "cwd": str(self.repo),
             "stage": {"title": title, "role": role}, "tools": ["read"], "requires": [],
             "writable_paths": list(grants), "job": None, "base": "b" * 40,
             "created_at": time.time() - 100, "worker_runtime": "pi"}))
        (call_dir / "status.json").write_text(json.dumps(
            {"state": state, "created_at": time.time() - 100,
             "finished_at": time.time() if finished else None,
             "checks_passed": checks_passed, "complete": complete}) + "\n")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with mock.patch.dict(os.environ,
                                 {key: "" for key in context.IDENTITY_ENV_KEYS},
                                 clear=False), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    def state(self, *extra):
        return self.run_cli("interactive", "state", "--folder", str(self.repo), *extra)

    def current_txt(self):
        return self.store.root / "context" / "state" / self.sid / "current.txt"

    def test_state_prints_the_block_and_records_state_restored(self):
        self.write_call("probe111222", state="running")
        code, out, err = self.state()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn(restore.AUTHORITY_SENTENCE, out)
        self.assertIn("probe111222", out)
        events = self.contexts.events_after(self.sid, 0, 50)
        restored = [event for event in events if event["kind"] == "state_restored"]
        self.assertEqual(len(restored), 1)
        # current.txt is refreshed and bounded.
        current = self.current_txt()
        self.assertTrue(current.is_file())
        self.assertLessEqual(current.stat().st_size, restore.RENDER_LIMIT)
        self.assertIn(restore.AUTHORITY_SENTENCE, current.read_text())

    def test_state_json_prints_the_record(self):
        code, out, err = self.state("--json")
        self.assertEqual((code, err), (0, ""), err)
        record = json.loads(out)
        self.assertEqual(record["session_id"], self.sid)
        self.assertEqual(set(record) - {"created_at", "path"}, {
            "schema_version", "snapshot_id", "session_id", "covered_through_seq",
            "repository_id", "worktree", "snapshot", "tree", "profile_hash",
            "authority", "unresolved_user_requests", "evidence_refs", "memory_refs",
            "graph_binding", "digest"})
        self.assertTrue(Path(record["path"]).is_file())

    def test_worktree_mismatch_is_refused_naming_both(self):
        other = self.root / "other-repo"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.invalid")
        (other / "README.md").write_text("other\n")
        git(other, "add", ".")
        git(other, "commit", "-qm", "initial")
        code, out, err = self.run_cli("interactive", "state", "--folder", str(other))
        self.assertEqual(code, 1)
        self.assertIn(str(self.repo), err)
        self.assertIn(str(other), err)

    def test_profile_drift_is_a_visible_line_not_a_failure(self):
        code, out, err = self.state()
        self.assertEqual((code, err), (0, ""), err)
        self.assertNotIn("drift", out.lower())
        # A profile change after enrollment is drift: same parse, different
        # bytes (the hash is over the exact bytes enrollment hashed).
        config = self.home / "config.json"
        config.write_text(config.read_text() + "\n")
        code, out, err = self.state()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("drift", out.lower())

    def test_without_a_session_it_says_so_and_prints_folder_authority(self):
        self.store.db.execute("DELETE FROM context_sessions")
        self.store.set_meta(context.ACTIVE_SESSION_META, None)
        code, out, err = self.state()
        self.assertEqual((code, err), (0, ""), err)
        self.assertIn("No enrolled", out)
        self.write_call("probe111222", state="running")
        code, out, err = self.state()
        self.assertEqual(code, 0)
        self.assertIn("No enrolled", out)
        self.assertIn("probe111222", out)

    def test_compacted_session_notice_appears_until_state_runs(self):
        self.contexts.append_event(self.sid, {
            "kind": "host_compaction", "event_id": f"{self.sid}:hc:1",
            "source": "claude", "authority": False, "payload": {"via": "hook"}})
        code, out, err = self.run_cli("interactive", "session", "status")
        self.assertEqual(code, 0)
        self.assertIn("Host context was compacted", err)
        self.assertIn("interactive state", err)
        # A second command still notices...
        code, out, err = self.run_cli("interactive", "session", "status")
        self.assertIn("Host context was compacted", err)
        # ...until `interactive state` re-read the authoritative state.
        code, out, err = self.state()
        self.assertEqual(code, 0)
        code, out, err = self.run_cli("interactive", "session", "status")
        self.assertNotIn("Host context was compacted", err)

    def test_session_status_reports_compaction_reinjection_per_host(self):
        code, out, _ = self.run_cli("interactive", "session", "status")
        self.assertEqual(code, 0)
        status = json.loads(out)
        self.assertIn("compaction_reinjection", status)
        for host in ("claude", "codex"):
            self.assertIn(host, status["compaction_reinjection"])
            entry = status["compaction_reinjection"][host]
            self.assertIn(entry["supported"], (True, False))
            self.assertIn("supported" if entry["supported"] else "unsupported",
                          entry["summary"])

    def test_crash_between_persist_and_current_recovers_on_the_next_command(self):
        stored = restore.refresh_current(self.store, self.sid)
        self.assertTrue(self.current_txt().is_file())
        self.current_txt().unlink()  # the crash: the snapshot row survived
        code, out, err = self.run_cli("interactive", "session", "status")
        self.assertEqual(code, 0)
        self.assertTrue(self.current_txt().is_file(), "the next command recovered it")
        self.assertIn(stored["digest"], self.current_txt().read_text())

    def test_reinjection_never_acts_on_the_checkout(self):
        self.write_call("probe111222", state="running")
        before = git(self.repo, "status", "--porcelain")
        self.state()
        restore.refresh_current(self.store, self.sid)
        self.run_cli("interactive", "session", "status")
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)


# -- persistence: table, JSONL mirror, rebuild -------------------------------

class SnapshotPersistenceTests(RestoreTestCase):
    def test_snapshots_persist_to_table_file_and_mirror(self):
        stored = restore.refresh_current(self.store, self.sid)
        rows = self.store.db.execute(
            "SELECT COUNT(*) FROM context_snapshots WHERE session_id=?",
            (self.sid,)).fetchone()[0]
        self.assertEqual(rows, 1)
        path = Path(stored["path"])
        self.assertEqual(path, self.store.root / "context" / "state"
                         / self.sid / f"{stored['snapshot_id']}.json")
        document = json.loads(path.read_text())
        self.assertEqual(document["digest"], stored["digest"])
        mirror = (self.store.root / "context_events.jsonl").read_text().splitlines()
        snapshot_lines = [json.loads(line) for line in mirror
                          if json.loads(line).get("record") == "snapshot"]
        self.assertEqual(len(snapshot_lines), 1)
        self.assertEqual(snapshot_lines[0]["snapshot_id"], stored["snapshot_id"])

    def test_jsonl_rebuild_restores_snapshots(self):
        stored = restore.refresh_current(self.store, self.sid)
        with self.store.db:
            self.store.db.execute("DELETE FROM context_snapshots")
        self.assertIsNone(self.contexts.latest_snapshot(self.sid))
        rebuilt = self.contexts.rebuild_from_jsonl()
        self.assertEqual(rebuilt["snapshots"], 1)
        latest = self.contexts.latest_snapshot(self.sid)
        self.assertEqual(latest["snapshot_id"], stored["snapshot_id"])
        self.assertEqual(latest["digest"], stored["digest"])
        # Idempotent: rebuilding again inserts nothing.
        self.assertEqual(self.contexts.rebuild_from_jsonl()["snapshots"], 0)

    def test_controller_events_keep_current_txt_fresh(self):
        self.write_call("probe111222", state="running")
        context.controller_event(self.store, "pause", subject="job-9", job_id="job-9",
                                 payload={"status": "paused_review"})
        current = self.current_txt()
        self.assertTrue(current.is_file())
        # The block is FRESH: it covers the event the controller just appended
        # and the call the controller record still shows running.
        text = current.read_text()
        self.assertIn("covered through event seq: 1", text)
        self.assertIn("probe111222", text)
        # A capture failure never fails the controller operation.
        with mock.patch.object(restore, "refresh_current", side_effect=OSError("boom")):
            seq = context.controller_event(self.store, "pause", subject="job-9",
                                           job_id="job-9")
        self.assertTrue(seq)
        kind, data = self.store.db.execute(
            "SELECT kind, data FROM events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(kind, "context_capture_failed")

    def test_spool_host_compaction_lines_ingest_as_events(self):
        spool = self.store.root / "context" / "spool" / f"{self.sid}.jsonl"
        spool.parent.mkdir(parents=True, exist_ok=True)
        spool.write_text(json.dumps(
            {"record": "host_compaction", "session_id": self.sid, "host": "claude",
             "event_id": "hookhc0001", "timestamp": 1793666400.0,
             "trigger": "compact"}) + "\n")
        report = host_context.ingest_spool(self.store)
        self.assertEqual(report["appended"], 1)
        (event,) = self.contexts.events_after(self.sid, 0, 10)
        self.assertEqual(event["kind"], "host_compaction")
        self.assertEqual(event["source"], "claude")
        self.assertIs(event["authority"], False)
        # Idempotent.
        self.assertEqual(host_context.ingest_spool(self.store)["appended"], 0)


# -- Stage 5 fix: the lock line reports only a really held flock -----------

class StaleLockTests(RestoreTestCase):
    """`state_authority` must report `lock_holder` only while the lock file's
    flock is really held (Stage 5 fix): the OS releases the flock when the
    holder exits, but the file's `holder` text survives — and surviving text
    alone must never be presented as a held lock in the authority block."""

    def lock_path(self):
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        return self.runtime / "locks" / f"{key}.lock"

    def test_held_lock_reports_the_holder_and_renders_held(self):
        self.hold_lock("probe111222")
        authority = restore.state_authority(self.store, str(self.repo))
        self.assertEqual(authority["lock_holder"]["holder"], "probe111222")
        self.assertIn("since", authority["lock_holder"])
        block = restore.render(restore.state_snapshot(self.store, self.sid))
        self.assertIn("folder lock: held by probe111222 since ", block)
        self.assertNotIn("folder lock: none", block)

    def test_released_lock_reports_none_and_renders_none(self):
        self.hold_lock("probe111222")
        self.release_lock()
        # The file and its holder text survive the release (the stale state).
        self.assertEqual(json.loads(self.lock_file.read_text())["holder"],
                         "probe111222")
        authority = restore.state_authority(self.store, str(self.repo))
        self.assertIsNone(authority["lock_holder"])
        block = restore.render(restore.state_snapshot(self.store, self.sid))
        self.assertIn("folder lock: none", block)
        self.assertNotIn("held by probe111222", block)

    def test_lock_text_without_any_flock_reports_none(self):
        path = self.lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(
            {"holder": "probe111222", "repository": str(self.repo),
             "since": time.time()}))
        self.assertIsNone(
            restore.state_authority(self.store, str(self.repo))["lock_holder"])

    def test_missing_and_invalid_lock_files_report_none(self):
        # A missing lock file...
        self.assertIsNone(
            restore.state_authority(self.store, str(self.repo))["lock_holder"])
        # ...and a lock file that is not valid JSON.
        path = self.lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not json{")
        self.assertIsNone(
            restore.state_authority(self.store, str(self.repo))["lock_holder"])

    def test_probe_creates_nothing_and_leaves_a_held_lock_held(self):
        path = self.lock_path()
        # Absent file: probing reports none and creates nothing (the probe's
        # descriptor is read-only and never O_CREAT).
        self.assertIsNone(
            restore.state_authority(self.store, str(self.repo))["lock_holder"])
        self.assertFalse(path.exists())
        # A held lock stays held across the probe: a second non-blocking
        # exclusive attempt from another descriptor still fails while held...
        self.hold_lock("probe111222")
        other = os.open(path, os.O_RDONLY)
        self.addCleanup(os.close, other)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertIsNotNone(
            restore.state_authority(self.store, str(self.repo))["lock_holder"])
        with self.assertRaises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # ...and succeeds once the holder releases.
        self.release_lock()
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other, fcntl.LOCK_UN)


if __name__ == "__main__":
    unittest.main()
