"""The nine offline workflow fixtures of Stage 5 Task 9a.

Every driver here runs the REAL controller code — the context store,
``restore`` state snapshots, the maintenance queue and its graph refresh,
the headless engine, the interactive CLI, the standalone hook, the OCR
reviewer — against fakes for every outside actor (Pi, OCR, claude-mem, the
hosts). Each driver returns a report with the plan's recovery gate
(``objective``, ``unresolved_requests``, ``workers_and_loops``,
``authority``, ``next_action``, ``late_events``, ``duplicate_dispatches``)
plus fixture-specific observations, so ``tests/test_context_workflow.py``
stays an assertion layer and Task 9b's live qualification can reuse the
same drivers with real backends.

Hermetic by construction: temp directories only, synthetic host
transcripts (shapes from ``tests/fixtures/context``), claude-mem pinned to
a closed port or a task-owned fake worker, a fake ``ocr`` binary, and the
Graphify extractor faked through the real ``GraphStore`` export path. No
model call, no real transcript, no real ``~/.claude``/``~/.codex``/``~/.pi``
is ever read.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import warnings
from pathlib import Path
from unittest import mock

from . import fakes

# Real controller code, driven by every fixture below.
from agent_harness import cli, context, host_context, memory, restore
from agent_harness.config import Config
from tests.profile_fixtures import LegacyConfig
from agent_harness.context import ContextStore
from agent_harness.engine import Engine
from agent_harness.folder import Folder
from agent_harness.graph import GraphStore, GraphifySettings, repository_identity
from agent_harness.headless import job_summary
from agent_harness.loops import FixLoops
from agent_harness.maintenance import MaintenanceQueue, UnavailableMemoryAdapter
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

# The plan's recovery gate, in report order.
GATE_KEYS = ("objective_restored", "unresolved_requests_restored",
             "workers_and_loops_restored", "authority_identical",
             "next_action_restored", "late_events_replayed", "duplicate_dispatches")


def gate(**values):
    """A recovery-gate dict: every key present, ``True`` only for the
    dimensions a fixture observes, ``None`` for the rest (never a guessed
    ``True`` — the tests assert exactly that), ``duplicate_dispatches``
    counted (default 0)."""
    result = {key: values.get(key) for key in GATE_KEYS}
    result["duplicate_dispatches"] = values.get("duplicate_dispatches", 0)
    return result


class WorkflowWorld:
    """One offline qualification world: a real repository, the controller
    runtime under a scratch profile home, and fakes for every outside
    actor. The CLI and the in-process drivers share the one store, exactly
    as the manager's commands do."""

    def __init__(self, *, with_code=True, graphify=True):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctx9a-")
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Test project\n")
        if with_code:
            (self.repo / "lib").mkdir()
            (self.repo / "lib" / "core.py").write_text(
                '"""Core helpers."""\n\n\ndef helper(value):\n    return value * 2\n')
            (self.repo / "tools").mkdir()
            (self.repo / "tools" / "cli.py").write_text(
                "from lib.core import helper\n\n\ndef main():\n    print(helper(2))\n")
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.home = self.root / "profile"
        self.home.mkdir()
        self.now = time.time()
        self.clock = lambda: self.now
        graphify_section = {"enabled": True, "python": sys.executable} if graphify else None
        LegacyConfig(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.scratch),
               graphify=graphify_section).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.contexts = ContextStore(self.store)
        self.builds = fakes.FakeBuilds()
        self.bridges = self.root / "bridges"
        self.bridges.mkdir()
        self.hook = fakes.HookHarness(self.root)
        self.engine = None
        self._patchers = []
        self._cleanups = []
        # claude-mem is unavailable unless a fixture starts a task-owned
        # fake worker: the closed port keeps every health probe hermetic.
        fakes.pin_closed_port(self)
        # The headless engine's manager consult resolves the host CLI before
        # every launch (Stage 5 Task 1c) and holds when it is missing: fake
        # supervisor CLIs on a controlled PATH and temp host configurations,
        # never the real ones (never read the real ~/.claude or ~/.codex).
        fakes.isolated_host_configs(self, self.root)

    # -- lifecycle -------------------------------------------------------

    def addCleanup(self, function):
        """unittest-style cleanup registration (pin_closed_port and the
        other suite helpers expect one)."""
        self._cleanups.append(function)

    def close(self):
        if self.engine is not None and self.engine.timer:
            self.engine.timer.cancel()
        for patcher in reversed(self._patchers):
            patcher.stop()
        self._patchers.clear()
        while self._cleanups:
            self._cleanups.pop()()
        try:
            self.store.db.close()
        finally:
            self.tmp.cleanup()

    def git(self, *args):
        import subprocess
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              text=True, capture_output=True, timeout=60).stdout.strip()

    # -- controller-record helpers (the shapes the runner/loop driver leave)

    def identity(self, host="claude", host_session_id="hs-1", worktree=None, **extra):
        worktree = Path(worktree or self.repo)
        return {"host": host, "host_session_id": host_session_id,
                "repository_id": repository_identity(Folder(worktree)),
                "worktree": str(worktree), "branch": "main",
                "head": self._head_of(worktree), "profile_hash": "p" * 16,
                "job_id": None, "owner_generation": 0, **extra}

    @staticmethod
    def _head_of(worktree):
        import subprocess
        return subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"],
                              check=True, text=True, capture_output=True,
                              timeout=60).stdout.strip()

    def enroll(self, host="claude", host_session_id="hs-1", worktree=None):
        """Enroll one host session for a worktree (idempotent, real store)."""
        return self.contexts.open_session(
            self.identity(host=host, host_session_id=host_session_id,
                          worktree=worktree))

    def runtime(self):
        return Path(self.store.root)

    def write_call(self, call_id, *, role="implement", state="running", title="Probe",
                   grants=(), worktree=None, finished=False, checks_passed=None,
                   complete=None, review=None):
        call_dir = self.runtime() / "calls" / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(worktree or self.repo),
             "repository": str(worktree or self.repo), "cwd": str(worktree or self.repo),
             "stage": {"title": title, "task": title, "role": role}, "tools": ["read"],
             "requires": [], "writable_paths": list(grants), "job": None,
             "base": "b" * 40, "created_at": time.time() - 100,
             "worker_runtime": "pi"}))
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

    def write_loop(self, loop_id, *, state="running", current_call=None,
                   rounds_used=1, rounds_allowed=3, worktree=None):
        loop_dir = self.runtime() / "loops" / loop_id
        loop_dir.mkdir(parents=True, exist_ok=True)
        (loop_dir / "loop.json").write_text(json.dumps(
            {"loop_id": loop_id, "folder": str(worktree or self.repo),
             "rounds_allowed": rounds_allowed, "rounds_used": rounds_used,
             "current_call": current_call, "state": state, "reason": None,
             "failure": None, "driver_pid": None, "stop_requested": False,
             "first_call": current_call, "created_at": time.time() - 100,
             "ended_at": time.time() if state != "running" else None}))
        return loop_dir

    def user_event(self, session_id, text, seq_hint="u"):
        return self.contexts.append_event(session_id, {
            "kind": "user_message", "event_id": f"{session_id}:user:{seq_hint}",
            "source": "claude", "authority": True,
            "payload": {"text": text, "direct": True}})

    def call_dir_ids(self):
        directory = self.runtime() / "calls"
        return sorted(path.name for path in directory.glob("*") if path.is_dir()) \
            if directory.is_dir() else []

    # -- the CLI and the standalone hook, exactly as the hosts run them ----

    def run_cli(self, argv):
        """Run one real ``trypulacion`` command over this world's home."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ,
                             {key: "" for key in context.IDENTITY_ENV_KEYS},
                             clear=False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            try:
                cli.main(["--home", str(self.home), *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def run_hook(self, host, event, payload, *, session_id=None, ingest=True):
        """Run the real standalone hook; optionally copy the bounded
        ``host_compaction`` spool line it wrote into the LIVE store's spool,
        so the controller's own ingest path (the next CLI command) picks it
        up exactly as production."""
        proc, seconds = self.hook.run(host, event, payload, store_root=self.store.root)
        spooled = None
        if ingest and session_id is not None:
            record = self.hook.spool_for(session_id, self.store.root)
            if record is not None:
                live = self.runtime() / "context" / "spool" / f"{session_id}.jsonl"
                live.parent.mkdir(parents=True, exist_ok=True)
                with live.open("a") as spool:
                    spool.write(json.dumps(record) + "\n")
                spooled = record
        return proc, seconds, spooled

    # -- the offline maintenance queue (fakes for Pi launches and Graphify) -

    def graph_store(self, **kwargs):
        options = {"toolchain": dict(fakes.FAKE_TOOLCHAIN), "builder": self.builds,
                   **kwargs}
        return GraphStore(self.store.root, GraphifySettings(enabled=True,
                                                            python=sys.executable),
                          **options)

    @contextlib.contextmanager
    def offline_queue(self):
        """Patch the MaintenanceQueue constructor (the one lazy import every
        caller uses) to inject the offline fakes: a scripted executor for
        the sandboxed Pi launch, the unavailable memory adapter, and the
        fake Graphify extractor through the real GraphStore export path."""
        from agent_harness import maintenance as maintenance_module
        real = maintenance_module.MaintenanceQueue

        def factory(cfg, store, **kwargs):
            kwargs.setdefault("executor", fakes.FakeExecutor())
            kwargs.setdefault("adapter", UnavailableMemoryAdapter())
            kwargs.setdefault("graph_store_factory", lambda task: self.graph_store())
            kwargs.setdefault("bridge_dir", str(self.bridges))
            return real(cfg, store, **kwargs)

        patcher = mock.patch.object(maintenance_module, "MaintenanceQueue", factory)
        patcher.start()
        self._patchers.append(patcher)
        try:
            yield
        finally:
            patcher.stop()
            with contextlib.suppress(ValueError):
                self._patchers.remove(patcher)

    def queue(self):
        """The real MaintenanceQueue over the offline fakes."""
        return MaintenanceQueue(self.cfg, self.store, executor=fakes.FakeExecutor(),
                                adapter=UnavailableMemoryAdapter(),
                                bridge_dir=str(self.bridges),
                                graph_store_factory=lambda task: self.graph_store())

    def offline_engine(self, *, outcomes=()):
        """The real headless engine over the fake supervisor/worker pair."""
        providers = fakes.FakeProviders(self.clock)
        workers = fakes.FakeWorkers(self.root)
        workers.outcomes = list(outcomes)
        self.engine = Engine(self.cfg, self.store, providers, workers, self.clock)
        self.providers, self.workers = providers, workers
        return self.engine


# -- fixture 1: a worker running during a native compaction -------------------

OBJECTIVE = "Add the greeting module with its documented helper"


def worker_during_native_compaction(world, host, interface):
    """A worker is running when the host compacts. Task 4 re-injection must
    restore it (no duplicate dispatch), whatever the interface."""
    session = world.enroll(host=host, host_session_id=f"{host}-9a-1")
    sid = session["session_id"]
    report = {"fixture": "worker_during_native_compaction",
              "host": host, "interface": interface}
    if interface == "interactive":
        # A real dispatch through the real WorkerCalls: the controller's own
        # call records, snapshot, lock — only the runner spawn is recorded.
        workers = WorkerCalls(world.cfg, world.store, world.home)
        launches, restore_spawn = fakes.recorded_worker_launches()
        try:
            result = workers.start(
                world.repo, {"title": "Implement greeting",
                             "task": OBJECTIVE,
                             "acceptance": "the module exists and helps"},
                grants=[])
            if result.get("status") != "started":
                report["gate"] = gate(duplicate_dispatches=0)
                report["start_refused"] = result
                return report
            call_id = result["call_id"]
            restore.refresh_current(world.store, sid)
            before = restore.state_snapshot(world.store, sid)
            dispatches_before = len(launches)
            # The host compacts: the real hook (Claude re-injects; Codex
            # records), the spool ingested by the next real command.
            event, payload = (("SessionStart", {"cwd": str(world.repo),
                                                "source": "compact"})
                              if host == "claude" else
                              ("PostCompact", {"cwd": str(world.repo),
                                               "trigger": "auto"}))
            proc, seconds, spooled = world.run_hook(host, event, payload,
                                                    session_id=sid)
            report["hook"] = {"returncode": proc.returncode,
                              "stdout_lines": len([line for line in proc.stdout
                                                   .splitlines() if line.strip()]),
                              "seconds": round(seconds, 3),
                              "spooled": bool(spooled)}
            code, out, err = world.run_cli(["interactive", "session", "status"])
            report["notice_after_compaction"] = host_context.COMPACTION_NOTICE in err
            code, out, err = world.run_cli(["interactive", "state",
                                            "--folder", str(world.repo)])
            report["state_exit"] = code
            code, out, err = world.run_cli(["interactive", "session", "status"])
            report["notice_cleared"] = host_context.COMPACTION_NOTICE not in err
            after = restore.state_snapshot(world.store, sid)
            status = json.loads((world.runtime() / "calls" / call_id /
                                 "status.json").read_text())
            objective_now = json.loads((world.runtime() / "calls" / call_id /
                                        "call.json").read_text())["stage"]["task"]
            block = restore.render(world.contexts.save_snapshot(after))
            compaction_seq = max(
                (event_row["seq"] for event_row in
                 world.contexts.events_after(sid, 0, 10_000)
                 if event_row["kind"] == "host_compaction"), default=0)
            report["gate"] = gate(
                objective_restored=objective_now == OBJECTIVE and call_id in block,
                unresolved_requests_restored="unresolved user requests" in block,
                workers_and_loops_restored=(
                    [c["id"] for c in after["authority"]["calls"]] == [call_id]
                    and status["state"] in ("starting", "running")),
                authority_identical=(after["authority"] == before["authority"]),
                next_action_restored=(report["notice_after_compaction"]
                                      and report["notice_cleared"]
                                      and code == 0),
                late_events_replayed=after["covered_through_seq"] >= compaction_seq,
                duplicate_dispatches=len(launches) - dispatches_before)
            report["call_id"] = call_id
            report["authority_calls"] = after["authority"]["calls"]
        finally:
            restore_spawn()
        return report
    # headless: the real engine dispatches one stage; the worker stays
    # active across the compaction and the wake must not re-dispatch.
    world.offline_engine(outcomes=[{"state": "running"}])
    engine, workers = world.engine, world.workers
    job = engine.add(OBJECTIVE, world.repo)
    # Wake until the stage is dispatched (plan first, then the worker call).
    for _ in range(5):
        engine.wake()
        if world.store.get(job["id"]).get("worker_call"):
            break
    dispatches_before = len(workers.started)
    job_before = job_summary(world.store.get(job["id"]), world.cfg)
    restore.refresh_current(world.store, sid)
    authority_before = restore.state_snapshot(world.store, sid)["authority"]
    event, payload = (("SessionStart", {"cwd": str(world.repo), "source": "compact"})
                      if host == "claude" else
                      ("PostCompact", {"cwd": str(world.repo), "trigger": "auto"}))
    proc, seconds, spooled = world.run_hook(host, event, payload, session_id=sid)
    code, out, err = world.run_cli(["interactive", "session", "status"])
    notice = host_context.COMPACTION_NOTICE in err
    code, out, err = world.run_cli(["interactive", "state", "--folder", str(world.repo)])
    progressed = engine.wake()
    job_after = job_summary(world.store.get(job["id"]), world.cfg)
    record = world.store.get(job["id"])
    authority_after = restore.state_snapshot(world.store, sid)["authority"]
    report.update({
        "notice_after_compaction": notice, "hook": {"returncode": proc.returncode,
                                                    "spooled": bool(spooled)},
        "job_before": job_before, "job_after": job_after,
        "wake_progressed": progressed,
        "gate": gate(
            objective_restored=record["objective"] == OBJECTIVE,
            workers_and_loops_restored=record.get("worker_call") is not None,
            authority_identical=authority_after == authority_before,
            next_action_restored=job_after == job_before,
            duplicate_dispatches=len(workers.started) - dispatches_before)})
    return report


# -- fixture 2: stage acceptance followed by a graph refresh (Task 7) ---------

def acceptance_then_graph_refresh(world, host, interface):
    """An accepted stage queues and runs its Graphify refresh (Task 7a);
    the acceptance controller event and the refreshed binding survive."""
    session = world.enroll(host=host, host_session_id=f"{host}-9a-2")
    sid = session["session_id"]
    report = {"fixture": "acceptance_then_graph_refresh",
              "host": host, "interface": interface}
    if interface == "interactive":
        world.user_event(sid, "Accept stage 1; keep the graph fresh.")
        (world.repo / "lib" / "greet.py").write_text("GREETING = 'hello'\n")
        world.git("add", ".")
        world.git("commit", "-qm", "greeting module")
        with world.offline_queue():
            code, out, err = world.run_cli(
                ["interactive", "accept", "--stage", "job-1:1"])
            accept_payload = json.loads(out) if out.strip() else {}
            run_code, run_out, run_err = world.run_cli(["maintenance", "run", "--json"])
        refresh = json.loads(run_out) if run_out.strip() else {}
        results = refresh.get("results") or [{}]
        snapshot = restore.state_snapshot(world.store, sid)
        events = world.contexts.events_after(sid, 0, 10_000)
        kinds = [event["kind"] for event in events]
        acceptance_seq = max((event["seq"] for event in events
                              if event["kind"] in restore.ACCEPTANCE_KINDS),
                             default=0)
        report.update({
            "accept_exit": code, "accept": accept_payload,
            "run_exit": run_code, "refresh_results": results,
            "task_state": results[0].get("state"),
            "builds": len(world.builds.calls),
            "stage_accepted_events": kinds.count("stage_accepted"),
            "binding": snapshot.get("graph_binding"),
            "unresolved": snapshot["unresolved_user_requests"],
            "gate": gate(
                # The conservative rule never infers resolution; the gate is
                # that nothing AFTER the acceptance is stuck unresolved.
                unresolved_requests_restored=all(
                    item["seq"] < acceptance_seq
                    for item in snapshot["unresolved_user_requests"]),
                next_action_restored=bool(accept_payload.get("task_id")),
                late_events_replayed="stage_accepted" in kinds,
                duplicate_dispatches=len(world.builds.calls) - 1)})
        return report
    # headless: the engine accepts the finished stage and queues the same
    # refresh through its own enqueue path (Task 7b).
    world.offline_engine()
    engine, workers = world.engine, world.workers
    job = engine.add(OBJECTIVE, world.repo)
    queued = []
    with world.offline_queue():
        for _ in range(20):
            if not engine.wake():
                break
        finished = world.store.get(job["id"])
        queued = [task for task in world.queue().tasks()
                  if task["requested_outputs"] == ["graph"]]
        results = [world.queue().run(task["task_id"]) for task in queued]
    record = world.store.get(job["id"])
    report.update({
        "job_status": finished["status"], "final_status": record["status"],
        "queued_tasks": [task["task_id"] for task in queued],
        "task_states": [result.get("state") for result in results],
        "builds": len(world.builds.calls),
        "gate": gate(
            objective_restored=record["objective"] == OBJECTIVE,
            next_action_restored=bool(queued),
            duplicate_dispatches=max(0, len(workers.started) - 1))})
    return report


# -- fixture 3: a user correction arriving around a compaction ---------------

def user_correction_around_compaction(world, host):
    """A direct user correction lands after the snapshot and around the
    compaction: the next re-injection replays it as an unresolved user
    request, never inferring resolution from the compacted summary."""
    session = world.enroll(host=host, host_session_id=f"{host}-9a-3")
    sid = session["session_id"]
    world.write_call("probe9a000003", state="running")
    restore.refresh_current(world.store, sid)
    before = restore.state_snapshot(world.store, sid)
    correction = "Correction: the greeting must also cover the docs."
    seq = world.user_event(sid, correction, "late")
    event, payload = (("SessionStart", {"cwd": str(world.repo), "source": "compact"})
                      if host == "claude" else
                      ("PostCompact", {"cwd": str(world.repo), "trigger": "auto"}))
    proc, _, spooled = world.run_hook(host, event, payload, session_id=sid)
    code, out, err = world.run_cli(["interactive", "session", "status"])
    notice = host_context.COMPACTION_NOTICE in err
    code, out, err = world.run_cli(["interactive", "state", "--folder", str(world.repo)])
    state_exit = code
    code, out, err = world.run_cli(["interactive", "session", "status"])
    notice_cleared = host_context.COMPACTION_NOTICE not in err
    after = restore.state_snapshot(world.store, sid)
    block = restore.render(world.contexts.save_snapshot(after))
    return {"fixture": "user_correction_around_compaction", "host": host,
            "notice_after_compaction": notice, "notice_cleared": notice_cleared,
            "state_exit": state_exit,
            "correction_seq": seq,
            "unresolved": after["unresolved_user_requests"],
            "summary_claim_absent": fakes.SUMMARY_CLAIM.split(";")[0] not in block,
            "hook": {"returncode": proc.returncode, "spooled": bool(spooled)},
            "gate": gate(
                objective_restored="probe9a000003" in block,
                unresolved_requests_restored=any(
                    item["seq"] == seq and correction in item["text"]
                    for item in after["unresolved_user_requests"]),
                workers_and_loops_restored=[c["id"] for c in after["authority"]["calls"]]
                                           == ["probe9a000003"],
                authority_identical=after["authority"] == before["authority"],
                next_action_restored=notice and notice_cleared and state_exit == 0,
                late_events_replayed=after["covered_through_seq"] >= seq,
                duplicate_dispatches=len(world.call_dir_ids()) - 1)}


# -- fixture 4: two worktrees, separate everything ---------------------------

def two_worktrees(world):
    """Two worktrees of one repository: separate sessions, event exports,
    stage bindings and claude-mem projects; one worktree's refresh never
    touches the other's records."""
    second = world.root / "wt2"
    world.git("worktree", "add", "-b", "wt2", str(second))
    first_session = world.enroll(host="claude", host_session_id="hs-9a-4",
                                 worktree=world.repo)
    second_session = world.enroll(host="codex", host_session_id="cs-9a-4",
                                  worktree=second)
    world.user_event(first_session["session_id"],
                     "Keep the main worktree's greeting work going.", "w1")
    world.user_event(second_session["session_id"],
                     "Finish the second worktree's experiment.", "w2")
    world.write_call("call9a0000w1", state="running", worktree=world.repo)
    world.write_call("call9a0000w2", state="running", worktree=second)
    export_one = world.contexts.snapshot_input(first_session["session_id"], 50)
    export_two = world.contexts.snapshot_input(second_session["session_id"], 50)
    projects = [memory.claude_mem_project(path)
                for path in (world.repo, second)]
    (second / "lib" / "extra.py").write_text("EXTRA = 1\n")
    import subprocess
    subprocess.run(["git", "-C", str(second), "add", "."], check=True,
                   capture_output=True, timeout=60)
    subprocess.run(["git", "-C", str(second), "commit", "-qm", "wt2 change"],
                   check=True, capture_output=True, timeout=60)
    with world.offline_queue():
        code, out, err = world.run_cli(["interactive", "accept", "--stage", "job-2:1"])
        accept_payload = json.loads(out) if out.strip() else {}
        world.run_cli(["maintenance", "run", "--json"])
    queue = world.queue()
    tasks = queue.tasks()
    worktrees = sorted({task.get("worktree") for task in tasks})
    snapshot_one = restore.state_snapshot(world.store, first_session["session_id"])
    snapshot_two = restore.state_snapshot(world.store, second_session["session_id"])
    return {"fixture": "two_worktrees",
            "sessions": [first_session["session_id"], second_session["session_id"]],
            "session_ids_differ": first_session["session_id"] != second_session["session_id"],
            "exports_differ": (export_one != export_two
                               and export_one.read_bytes() != export_two.read_bytes()),
            "claude_mem_projects": projects,
            "accept": accept_payload,
            "task_worktrees": worktrees,
            "authority_one": [c["id"] for c in snapshot_one["authority"]["calls"]],
            "authority_two": [c["id"] for c in snapshot_two["authority"]["calls"]],
            "gate": gate(
                workers_and_loops_restored=(snapshot_one["authority"]["calls"][0]["id"]
                                            == "call9a0000w1"
                                            and snapshot_two["authority"]["calls"][0]["id"]
                                            == "call9a0000w2"),
                next_action_restored=bool(accept_payload.get("task_id")),
                duplicate_dispatches=len(tasks) - 1)}


# -- fixture 5: compaction with and without a supported hook -----------------

def compaction_hook_support(world, host):
    """Native compaction with a supported hook re-injects directly; without
    one (nothing installed) the limitation is reported and the harness
    notice covers recovery until `interactive state` runs."""
    session = world.enroll(host=host, host_session_id=f"{host}-9a-5")
    sid = session["session_id"]
    world.write_call("probe9a000005", state="running")
    restore.refresh_current(world.store, sid)
    # Without: nothing installed in the scratch host home.
    unsupported = host_context.compaction_reinjection_state(host, home=world.hook.home)
    transcript = fakes.synthetic_transcript(host, world.root / f"{host}-9a.jsonl")
    imported = host_context.import_events(host, transcript)
    for event in imported["events"]:
        world.contexts.append_event(sid, {**event,
                                          "event_id": f"{sid}:{event['event_id']}"})
    code, out, err = world.run_cli(["interactive", "session", "status"])
    notice_without_hook = host_context.COMPACTION_NOTICE in err
    code, out, err = world.run_cli(["interactive", "state", "--folder", str(world.repo)])
    state_exit = code
    code, out, err = world.run_cli(["interactive", "session", "status"])
    notice_cleared = host_context.COMPACTION_NOTICE not in err
    # With: the marked SessionStart hook installed in the scratch host home.
    import shutil
    script = world.hook.script
    marked = {"hooks": {"SessionStart": [
        {"matcher": "startup|resume|clear|compact", "hooks": [
            {"type": "command",
             "command": ": trypulacion-hook-form=1; "
                        f"'{script}' --host {host} SessionStart",
             "timeout": 5}]}]}}
    for directory, name in ((world.hook.home / ".claude", "settings.json"),
                            (world.hook.home / ".codex", "hooks.json")):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(json.dumps(marked))
    supported = host_context.compaction_reinjection_state(host, home=world.hook.home)
    proc, seconds, spooled = world.run_hook(host, "SessionStart",
                                            {"cwd": str(world.repo),
                                             "source": "compact"}, session_id=sid)
    injected = bool(proc.stdout.strip()) and any(
        "authoritative harness state" in line for line in proc.stdout.splitlines())
    return {"fixture": "compaction_hook_support", "host": host,
            "unsupported": unsupported, "supported": supported,
            "state_exit": state_exit,
            "imported_kinds": [event["kind"] for event in imported["events"]],
            "notice_without_hook": notice_without_hook,
            "notice_cleared_after_state": notice_cleared,
            "hook_reinjection": injected,
            "hook_seconds": round(seconds, 3),
            "gate": gate(
                next_action_restored=(notice_without_hook and notice_cleared
                                      and bool(supported.get("supported"))),
                late_events_replayed=bool(imported["events"]),
                duplicate_dispatches=len(world.call_dir_ids()) - 1)}


# -- fixture 6: missing plugin trust (Task 1 hold reasons) --------------------

def missing_plugin_trust(case):
    """Distinguish an untrusted harness hook from a missing optional plugin."""
    from agent_harness import manager_profile
    report = {"fixture": "missing_plugin_trust"}
    holds = {}
    for host in ("codex", "claude"):
        profile = case.resolve(host, "headless")
        reasons = manager_profile.hold_reasons(profile)
        holds[host] = reasons
        if host == "codex":
            # Installed hooks whose trust Codex cannot verify offline hold.
            report["codex_profile_hooks"] = profile["hooks"]
        else:
            # Claude settings-resident hooks need no separate trust grant.
            report["claude_profile_hooks"] = profile["hooks"]
    cfg = case.cfg(integration_sources={
        "ecc": str(case.sources / "ecc"), "superpowers": str(case.sources / "gone"),
        "ponytail": str(case.sources / "ponytail"),
        "pi_memory": str(case.pi_memory)})
    (case.codex_home / "hooks.json").unlink()  # isolates the capability hold
    host_settings = (case.codex_home / "config.toml").read_bytes()
    untrusted = {"state": "untrusted", "enabled": True, "available_in_mode": True,
                 "basis": "host reports plugin is untrusted", "tools": ["ctx_execute"]}
    with mock.patch.object(manager_profile, "_context_mode_component", return_value=untrusted):
        missing_profile = case.resolve("codex", "headless", cfg=cfg)
    missing_holds = manager_profile.hold_reasons(missing_profile)
    missing_warning = next((item["reason"] for item in missing_profile["limitations"]
                            if item["capability"] == "superpowers"), "")
    trust_warning = next((item["reason"] for item in missing_profile["limitations"]
                          if item["capability"] == "context_mode" and "trust" in item["reason"]), "")
    clean_cfg = case.cfg()
    clean_holds = {}
    for host in ("codex", "claude"):
        clean_holds[host] = manager_profile.hold_reasons(
            case.resolve(host, "headless", cfg=clean_cfg))
    report.update({
        "holds": holds, "missing_integration_holds": missing_holds,
        "missing_integration_warning": missing_warning,
        "untrusted_plugin_available": missing_profile["context_mode"]["available_in_mode"],
        "untrusted_plugin_warning": trust_warning,
        "host_settings_unchanged": (case.codex_home / "config.toml").read_bytes() == host_settings,
        "clean_holds": clean_holds,
        "claude_not_held": not holds["claude"],
        "gate": gate(
            next_action_restored=(
                bool(holds["codex"]) and "/hooks" in holds["codex"][0]
                and not missing_holds and "integration_sources.superpowers" in missing_warning
                and not missing_profile["context_mode"]["available_in_mode"] and "host settings" in trust_warning
                and not any(clean_holds.values())),
            duplicate_dispatches=0)})
    return report


# -- fixture 7: worker quota exhaustion --------------------------------------

def worker_quota_exhaustion(world):
    """An exhausted worker account holds the work — a plain call, a fix
    loop and a headless job each refuse, pause or wait; nothing is retried
    in a tight loop and nothing is switched to another runtime."""
    report = {"fixture": "worker_quota_exhaustion"}
    blocked_until = world.now + 600
    world.store.set_meta("quota_zai",
                         {"reset_at": blocked_until, "blocked_until": blocked_until})
    workers = WorkerCalls(world.cfg, world.store, world.home)
    stage = {"title": "Implement greeting", "task": OBJECTIVE,
             "acceptance": "the module exists"}
    refused = workers.start(world.repo, stage)
    loops = FixLoops(workers)
    loop_refused = loops.start(world.repo, stage)
    retried = workers.start(world.repo, stage)
    call_dirs = world.call_dir_ids()
    loop_dirs = sorted(path.name for path in (world.runtime() / "loops").glob("*")) \
        if (world.runtime() / "loops").is_dir() else []
    # The headless half: the real engine pauses the job for the reset and
    # dispatches exactly once after it.
    world.offline_engine()
    engine, fake_workers = world.engine, world.workers
    world.providers.blocked["zai"] = True
    job = engine.add(OBJECTIVE, world.repo)
    engine.wake()
    paused = job_summary(world.store.get(job["id"]), world.cfg)
    dispatches_while_held = len(fake_workers.started)
    engine.wake()
    still_held = job_summary(world.store.get(job["id"]), world.cfg)
    world.providers.blocked["zai"] = False
    world.now = blocked_until + 1
    engine.wake()
    for _ in range(20):
        if not engine.wake():
            break
    finished = world.store.get(job["id"])
    report.update({
        "plain_call_refusal": refused,
        "loop_refusal": loop_refused,
        "second_refusal": retried,
        "call_dirs_after_refusals": call_dirs,
        "loop_dirs_after_refusal": loop_dirs,
        "job_paused": paused,
        "job_still_held": still_held,
        "job_finished": job_summary(finished, world.cfg),
        "objective": finished["objective"],
        "held_not_switched": (refused.get("status") == "worker_drained"
                              and loop_refused.get("status") == "worker_drained"),
        "gate": gate(
            objective_restored=finished["objective"] == OBJECTIVE,
            workers_and_loops_restored=not call_dirs and not loop_dirs,
            next_action_restored=(paused["status"] == "paused_usage"
                                  and bool(paused.get("resume_at"))
                                  and still_held["status"] == "paused_usage"),
            duplicate_dispatches=len(fake_workers.started) - 1)})
    return report


# -- fixture 8: claude-mem outage --------------------------------------------

def claude_mem_outage(world):
    """claude-mem unreachable: every memory reference answers
    ``unavailable`` honestly and the state re-injection is unaffected."""
    session = world.enroll(host="claude", host_session_id="hs-9a-8")
    sid = session["session_id"]
    world.write_call("probe9a000008", state="running")
    outage_refs = restore.memory_refs(str(world.repo))
    outage_health = memory.worker_health()
    before = restore.state_snapshot(world.store, sid)
    code, out, err = world.run_cli(["interactive", "state", "--folder", str(world.repo)])
    after = restore.state_snapshot(world.store, sid)
    block = restore.render(world.contexts.save_snapshot(after))
    # The same world with a healthy task-owned worker: available, and the
    # snapshot's controller half is byte-identical.
    worker = fakes.FakeClaudeMem(fakes.observations())
    try:
        with mock.patch.dict(os.environ,
                             {"CLAUDE_MEM_WORKER_PORT": str(worker.port)},
                             clear=False):
            healthy_refs = restore.memory_refs(str(world.repo))
            healthy_health = memory.worker_health()
            healthy = restore.state_snapshot(world.store, sid)
    finally:
        worker.close()
    controller_keys = ("authority", "unresolved_user_requests", "evidence_refs")
    return {"fixture": "claude_mem_outage",
            "outage_refs": outage_refs, "outage_health": outage_health,
            "healthy_refs": healthy_refs, "healthy_health": healthy_health,
            "state_exit": code,
            "projects": {path: memory.claude_mem_project(path)
                         for path in (str(world.repo), str(world.root / "wt-none"))},
            "controller_half_identical": all(
                before[key] == healthy[key] for key in controller_keys),
            "block_names_call": "probe9a000008" in block,
            "outage_honest": (outage_refs.get("status") == "unavailable"
                              and healthy_refs.get("status") != "unavailable"),
            "re_injection_unaffected": all(
                before[key] == after[key] for key in controller_keys),
            "gate": gate(
                objective_restored="probe9a000008" in block,
                workers_and_loops_restored=[c["id"] for c in after["authority"]["calls"]]
                                           == ["probe9a000008"],
                authority_identical=after["authority"] == before["authority"],
                next_action_restored=code == 0,
                duplicate_dispatches=len(world.call_dir_ids()) - 1)}


# -- fixture 9: partial OCR results ------------------------------------------

def partial_ocr_results():
    """A partial OCR review — a budget exhausted mid-run, and a result whose
    completeness it cannot prove — holds: never a fabricated pass, never a
    silent fallback to another backend, the manager's decision named."""
    from agent_harness.plugins.ocr import reviewers
    from test_ocr_reviewer import OcrWorld
    world = OcrWorld("setUp")
    world.setUp()
    try:
        # Unknown completeness: the run completes with exit zero but the
        # document proves no per-file completion — a hold by rule (8a).
        world.write_result(_ocr_fixture("result_unknown_coverage.json"))
        held = world.run_backend_review(ident="ocr9a-unknown")
        # A budget-exhausted partial result: exit zero, explicit partial
        # budget marker — still incomplete, still unknown quality.
        raw = world.run_record(document="result_budget_partial.json")
        budget = reviewers.normalize_ocr_result(raw, world.expected())
        seen = world.seen()
        result = held.get("result") or {}
        argv_backends = [entry["argv"][0] for entry in seen]
        # The model-backed invocations only: preview probes are argv[1]
        # "review" WITH --preview; a real review run has no --preview.
        review_runs = [entry for entry in seen
                       if entry["argv"][1:2] == ["review"]
                       and "--preview" not in entry["argv"]]
        return {"fixture": "partial_ocr_results",
                "held_record": {"backend": held.get("backend"),
                                 "status": held.get("status"),
                                 "failure": (result.get("failure") or {}).get("kind"),
                                 "quality": result.get("quality_verdict"),
                                 "complete": result.get("complete")},
                "budget_normalize": {"complete": budget.get("complete"),
                                       "failure": (budget.get("failure") or {}).get("kind"),
                                       "quality": budget.get("quality_verdict")},
                "ocr_invocations": len(seen),
                "review_runs": len(review_runs),
                "only_ocr_dispatched": all("ocr" in str(name) for name in argv_backends),
                "never_a_pass": (result.get("quality_verdict") == "unknown"
                                 and result.get("complete") is False
                                 and budget.get("complete") is False
                                 and (budget.get("failure") or {}).get("kind") == "budget"),
                "no_fallback": all("ocr" in str(name) for name in argv_backends),
                "gate": gate(
                    next_action_restored=(held.get("status") == "held"
                                          and (result.get("failure") or {}).get("kind")
                                          == "unknown_coverage"),
                    duplicate_dispatches=max(0, len(review_runs) - 1))}
    finally:
        world.doCleanups()


def _ocr_fixture(name):
    from test_ocr_reviewer import FIXTURES as OCR_FIXTURES
    return json.loads((OCR_FIXTURES / name).read_text())
