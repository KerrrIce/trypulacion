"""Offline unit tests for tests/token_test/measure.py (Task 6 Step 2).

Every log here is synthetic: the Codex rollout lines copy the recorded probe
shapes (.trypulacion/stages/token-probe-format.json) with invented IDs,
paths and numbers, and the runtimes are temporary SQLite files using the
Store event schema (jobs/events tables, JSON `data` columns). No model is
invoked and nothing outside a TemporaryDirectory is read or written.

These tests deliberately run measure.py exactly the way the token test will
(subprocess CLI), so they cover the printed JSON contract and the loud
non-zero exits, not internal helpers.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# The authoritative role-report contract: the same validate_role_report the
# workflow runs on status["report"] (workflow.py review collection), used here
# to keep the synthetic fixture at the real v2 review-report format.
from agent_harness.contract import validate_role_report

REPO = Path(__file__).resolve().parent.parent
MEASURE = REPO / "tests" / "token_test" / "measure.py"
MODEL = "gpt-6.1-terra"
EFFORT = "high"
SINCE = 1793578400.0


def run_measure(*args):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, str(MEASURE), *map(str, args)],
                          capture_output=True, text=True, env=env)


def write_rollout(path, records):
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n")
    return path


def turn_context(ts, model=MODEL, effort=EFFORT):
    return {"timestamp": ts, "type": "turn_context", "payload": {"model": model, "effort": effort}}


def usage(tokens_in, cached, out, reason):
    body = {"input_tokens": tokens_in, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
            "output_tokens": out, "reasoning_output_tokens": reason,
            "total_tokens": tokens_in + out}
    return {"total_token_usage": body, "last_token_usage": dict(body),
            "last_usage_includes_reasoning": True, "model_context_window": 475000}


def token_count(ts, tokens_in, cached, out, reason):
    return {"timestamp": ts, "type": "event_msg",
            "payload": {"type": "token_count", "info": usage(tokens_in, cached, out, reason)}}


def exec_call(ts, call_id, cmd="", wrapper="exec_command"):
    """A custom_tool_call exec wrapper: the recorded probe shapes or the
    observed non-shell metadata-discovery wrapper (token-observed-other-
    wrappers.json)."""
    if wrapper == "exec_command":
        body = 'const r = await tools.exec_command({cmd:%s,yield_time_ms:1000}); text(JSON.stringify(r))\n' \
               % json.dumps(cmd)
    elif wrapper == "discovery":
        body = 'text(ALL_TOOLS.filter(x => /superpowers|ponytail|skill/i.test(x.name)));\n'
    else:
        body = ('const r = await tools.write_stdin({session_id:4242,chars:"",yield_time_ms:60000}); '
                'text(JSON.stringify(r))\n')
    return {"timestamp": ts, "ordinal": 15, "type": "response_item",
            "payload": {"type": "custom_tool_call", "id": "ctc_" + call_id, "status": "completed",
                        "call_id": call_id, "name": "exec", "input": body}}


def wait_call(ts, call_id, arguments):
    return {"timestamp": ts, "ordinal": 25, "type": "response_item",
            "payload": {"type": "function_call", "status": "completed", "id": "fc_" + call_id,
                        "name": "wait", "arguments": arguments, "call_id": call_id}}


def call_output(ts, call_id, function=False):
    return {"timestamp": ts, "ordinal": 27, "type": "response_item",
            "payload": {"type": "function_call_output" if function else "custom_tool_call_output",
                        "id": "out_" + call_id, "call_id": call_id, "output": "done"}}


def make_runtime(home, events, jobs=(), config=None):
    """A minimal Store-shaped runtime: .runtime/state.sqlite3 plus call dirs."""
    runtime = home / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(runtime / "state.sqlite3")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, timestamp REAL, kind TEXT, data TEXT);
    """)
    db.execute("DELETE FROM events")
    db.execute("DELETE FROM jobs")
    for ident, (ts, kind, data) in enumerate(events, 1):
        db.execute("INSERT INTO events VALUES(?,?,?,?)", (ident, ts, kind, json.dumps(data)))
    for job in jobs:
        db.execute("INSERT INTO jobs VALUES(?,?)", (job["id"], json.dumps(job)))
    db.commit()
    db.close()
    if config is not None:
        (home / "config.json").write_text(json.dumps(config))
    return runtime


def call_dir(runtime, call_id):
    directory = runtime / "calls" / call_id
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def manager_consult(runtime, call_id, tokens=(1000, 900, 100, 10), model=MODEL, folder="/repo",
                     decision=None):
    directory = call_dir(runtime, call_id)
    (directory / "stdout.log").write_text(
        json.dumps({"type": "turn.started"}) + "\n" +
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": tokens[0], "cached_input_tokens": tokens[1],
            "cache_write_input_tokens": 0, "output_tokens": tokens[2],
            "reasoning_output_tokens": tokens[3]}}) + "\n")
    if decision is not None:
        (directory / "response.txt").write_text(json.dumps(decision))
    return {"call_id": call_id, "provider": "codex", "role": "manager", "effort": EFFORT,
            "model": model, "command": ["codex", "exec", "--cd", folder], "tools": None}


STAGE = {"title": "parse_duration", "task": "synthetic", "acceptance": "synthetic",
         "worker_tools": ["read"], "required_tools": [], "worker_cwd": "",
         "worker_runtime": "pi"}
PLAN_DECISION = {"stages": [dict(STAGE, role="implement", skills=[], checks=[])],
                 "permission_requests": [], "needs_input": False, "questions": []}
APPROVE_DECISION = {"verdict": "approve", "feedback": "", "handoff": "stage accepted",
                    "worker_tools": ["read"], "required_tools": [], "worker_cwd": "",
                    "remaining_stages": [], "permission_requests": [], "skills": []}
REPLAN_DECISION = {"verdict": "replan", "feedback": "redo the stage",
                   "handoff": "", "worker_tools": ["read"], "required_tools": [],
                   "worker_cwd": "", "remaining_stages": [dict(STAGE, role="implement",
                                                                skills=[], checks=[])],
                   "permission_requests": [], "skills": []}


def review_report(blocking):
    """A realistic v2 reviewer report (contract.role_report_schema for a
    review role): the object the real harness serializes into status.json.
    A blocking review is still a completed report — complete=true with
    status=done, per the contract — and blocks through its fail verdicts,
    failed check and critical finding."""
    verdict = "fail" if blocking else "pass"
    return {
        "summary": "synthetic review", "complete": True,
        "checks": [{"command": "synthetic", "passed": not blocking, "evidence": "synthetic"}],
        "risks": "", "report_version": "2", "role": "task_review",
        "status": "done", "questions": [],
        "spec_verdict": verdict, "quality_verdict": verdict,
        "reviewed_base": "refs/agent-manager/w1/base",
        "reviewed_head": "refs/agent-manager/w1/after",
        "findings": [] if not blocking else
        [{"severity": "critical", "file": "app.py", "evidence": "synthetic",
          "recommendation": "fix it"}]}


class ReviewFixtureContractTests(unittest.TestCase):
    """The synthetic reviewer fixture must stay a valid v2 task_review report
    under the authoritative role contract — the same validate_role_report the
    workflow runs on status["report"] — so the fixture cannot drift from the
    real format the decoder is tested against."""

    def test_fixture_reports_pass_the_role_contract(self):
        for blocking in (False, True):
            with self.subTest(blocking=blocking):
                report = validate_role_report(json.dumps(review_report(blocking)),
                                              "task_review")
                self.assertIs(report["complete"], True)
                self.assertEqual(report["status"], "done")


def worker_call(runtime, call_id, job, role="implement", blocking=None, serialized=False):
    directory = call_dir(runtime, call_id)
    (directory / "call.json").write_text(json.dumps(
        {"call_id": call_id, "job": job, "folder": "/repo", "stage": {"role": role}}))
    status = {"state": "finished"}
    if blocking is not None:
        report = review_report(blocking)
        # The real runtime stores the reviewer's report as its serialized
        # JSON text (token-headless-real-format.json); synthetic fixtures
        # historically embedded the object. Both forms must gate identically.
        status["report"] = json.dumps(report) if serialized else report
    (directory / "status.json").write_text(json.dumps(status))


class InteractiveMeasureTests(unittest.TestCase):
    """measure.py interactive over a synthetic rollout and runtime."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.rollout = self.home / "rollout.jsonl"
        self.runtime = make_runtime(self.home, [
            (SINCE + 100, "worker_call_started", {"call_id": "w1", "title": "stage one"}),
            (SINCE + 101, "worker_call_started", {"call_id": "w2", "title": "stage two"}),
        ])

    def tearDown(self):
        self.tmp.cleanup()

    def test_approved_synthetic_case(self):
        """Two turn_context lines, three token counts and one call each of
        worker wait, worker show, unittest and the wait tool: exact metrics."""
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            token_count("2026-11-02T00:12:45.396Z", 100, 80, 10, 5),
            exec_call("2026-11-02T00:12:50.000Z", "c1", "trypulacion worker wait abc123"),
            call_output("2026-11-02T00:12:51.000Z", "c1"),
            token_count("2026-11-02T00:12:55.000Z", 200, 150, 20, 8),
            exec_call("2026-11-02T00:12:56.000Z", "c2", "trypulacion worker show abc123"),
            call_output("2026-11-02T00:12:56.500Z", "c2"),
            exec_call("2026-11-02T00:12:57.000Z", "c3", "python3 -m unittest discover -s tests"),
            call_output("2026-11-02T00:12:58.000Z", "c3"),
            wait_call("2026-11-02T00:12:59.000Z", "c4", '{"cell_id":"9","yield_time_ms":30000}'),
            call_output("2026-11-02T00:13:26.870Z", "c4", function=True),
            token_count("2026-11-02T00:13:30.000Z", 300, 250, 30, 12),
            turn_context("2026-11-02T00:13:31.000Z"),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "model": MODEL, "effort": EFFORT, "model_turns": 3,
            "tokens": {"input_tokens": 300, "cached_input_tokens": 250, "output_tokens": 30,
                       "reasoning_output_tokens": 12, "uncached_input": 50},
            "tool_calls": 4,
            "by_class": {"wait": 2, "show": 1, "test": 1, "diff": 0, "dispatch": 0, "other": 0},
            "worker_calls": 2, "loops": 0,
            "per_worker_call": {"wait": 1.0, "show": 0.5, "test": 0.5, "diff": 0.0,
                                "dispatch": 0.0, "other": 0.0},
            "longest_wait_seconds": 27.87,
        })

    def test_real_exec_and_wait_shapes_are_waits(self):
        """The probe's actual shapes: an exec sleep command, a write_stdin
        wrapper and a wait tool call all classify as waits, with the wall time
        taken from correlated call/output timestamps."""
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            exec_call("2026-11-02T00:12:44.153Z", "c1", "sleep 900; echo probe-done"),
            call_output("2026-11-02T00:12:45.394Z", "c1"),
            exec_call("2026-11-02T00:12:49.378Z", "c2", "", wrapper="write_stdin"),
            call_output("2026-11-02T00:13:20.388Z", "c2"),
            wait_call("2026-11-02T00:13:21.525Z", "c3", '{"cell_id":"2","yield_time_ms":30000}'),
            call_output("2026-11-02T00:13:49.395Z", "c3", function=True),
            token_count("2026-11-02T00:13:50.000Z", 10, 5, 2, 1),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["by_class"], {"wait": 3, "show": 0, "test": 0,
                                               "diff": 0, "dispatch": 0, "other": 0})
        self.assertEqual(metrics["tool_calls"], 3)
        self.assertAlmostEqual(metrics["longest_wait_seconds"], 31.01, places=3)

    def test_non_shell_exec_discovery_classifies_other(self):
        """The observed non-shell exec wrapper (metadata discovery over
        ALL_TOOLS, .trypulacion/stages/token-observed-other-wrappers.json)
        runs no shell command and is a known format: it counts as other
        instead of aborting the measurement."""
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            exec_call("2026-11-02T00:12:50.000Z", "c1", wrapper="discovery"),
            call_output("2026-11-02T00:12:51.000Z", "c1"),
            token_count("2026-11-02T00:12:52.000Z", 10, 5, 2, 1),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["by_class"], {"wait": 0, "show": 0, "test": 0,
                                               "diff": 0, "dispatch": 0, "other": 1})
        self.assertEqual(metrics["tool_calls"], 1)
        self.assertEqual(metrics["longest_wait_seconds"], 0.0)

    def test_exec_wrapper_without_cmd_literal_fails_loudly(self):
        """A wrapper that drives tools.exec_command without a cmd string
        literal is a changed wrapper format: still a loud failure."""
        call = exec_call("2026-11-02T00:12:50.000Z", "c1")
        call["payload"]["input"] = (
            'const r = await tools.exec_command({yield_time_ms:1000}); text(r)\n')
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            call,
            token_count("2026-11-02T00:12:52.000Z", 10, 5, 2, 1),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cmd", result.stderr)

    def test_loop_started_events_count(self):
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            token_count("2026-11-02T00:12:45.396Z", 10, 5, 2, 1),
        ])
        make_runtime(self.home, [
            (SINCE + 100, "worker_call_started", {"call_id": "w1"}),
            (SINCE + 101, "loop_started", {"loop_id": "l1", "call_id": "w1", "rounds": 2}),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.home / ".runtime", "--since", SINCE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["loops"], 1)

    def test_wrong_model_aborts_loudly(self):
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z", model="gpt-5.2-mini"),
            token_count("2026-11-02T00:12:45.396Z", 10, 5, 2, 1),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("model", result.stderr)

    def test_wrong_effort_aborts_loudly(self):
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z", effort="low"),
            token_count("2026-11-02T00:12:45.396Z", 10, 5, 2, 1),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("effort", result.stderr)

    def test_missing_token_counts_fail_loudly(self):
        write_rollout(self.rollout, [turn_context("2026-11-02T00:12:42.381Z")])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("token_count", result.stderr)

    def test_malformed_usage_fails_loudly(self):
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            {"timestamp": "2026-11-02T00:12:45.396Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {"last_token_usage": {}}}},
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("total_token_usage", result.stderr)

    def test_unparseable_rollout_line_fails_loudly(self):
        self.rollout.write_text(
            json.dumps(turn_context("2026-11-02T00:12:42.381Z")) + "\nnot json\n")
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rollout", result.stderr.lower())

    def test_no_worker_calls_after_since_fails_loudly(self):
        write_rollout(self.rollout, [
            turn_context("2026-11-02T00:12:42.381Z"),
            token_count("2026-11-02T00:12:45.396Z", 10, 5, 2, 1),
        ])
        result = run_measure("interactive", "--rollout", self.rollout,
                             "--runtime", self.runtime, "--since", SINCE + 1000)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("worker_call_started", result.stderr)


class HeadlessMeasureTests(unittest.TestCase):
    """measure.py headless over a synthetic runtime with job-scoped events."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.runtime = self.home / ".runtime"
        self.job = {"id": "job1", "status": "completed", "folder": str(self.home / "repo")}

    def tearDown(self):
        self.tmp.cleanup()

    def green_events(self, review_blocking=False):
        events = [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "call_started", manager_consult(self.runtime, "m1",
                                                         decision=PLAN_DECISION)),
            (SINCE + 3, "manager_decided", {"job_id": "job1", "stage": 1}),
            (SINCE + 4, "worker_call_started", {"call_id": "w1", "title": "parse_duration"}),
            (SINCE + 5, "worker_call_finished",
             {"call_id": "w1", "state": "finished", "complete": True, "checks_passed": True}),
            (SINCE + 6, "worker_call_started", {"call_id": "r1", "title": "parse_duration"}),
            (SINCE + 7, "worker_call_finished",
             {"call_id": "r1", "state": "finished", "complete": True}),
            (SINCE + 8, "call_started", manager_consult(self.runtime, "m2", tokens=(500, 450, 50, 5),
                                                         decision=APPROVE_DECISION)),
            (SINCE + 9, "manager_decided", {"job_id": "job1", "stage": 1}),
            (SINCE + 10, "stage_accepted", {"job_id": "job1"}),
        ]
        worker_call(self.runtime, "w1", "job1")
        worker_call(self.runtime, "r1", "job1", role="task_review", blocking=review_blocking)
        return events

    def run_headless(self, job="job1"):
        return run_measure("headless", "--runtime", self.runtime, "--job", job)

    def test_green_run_metrics(self):
        make_runtime(self.home, self.green_events(), jobs=[self.job])
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "consults": 2,
            "supervisor_tokens": {"input_tokens": 1500, "cached_input_tokens": 1350,
                                  "output_tokens": 150, "reasoning_output_tokens": 15},
            "manager_decided": 2, "auto_fix": 0, "worker_calls": 2,
            "final_status": "completed", "consult_after_red": 0,
        })

    def test_consult_log_without_turn_completed_fails_loudly(self):
        events = [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "call_started", manager_consult(self.runtime, "m1")),
            (SINCE + 3, "manager_decided", {"job_id": "job1", "stage": 1}),
        ]
        # A consult whose codex stream never reached turn.completed.
        (self.runtime / "calls" / "m1" / "stdout.log").write_text(
            json.dumps({"type": "turn.started"}) + "\n")
        make_runtime(self.home, events, jobs=[self.job])
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("turn.completed", result.stderr)

    def test_blocking_review_with_budget_remaining_counts(self):
        make_runtime(self.home, self.green_events(review_blocking=True), jobs=[self.job])
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["consult_after_red"], 1)

    def test_serialized_green_review_matches_dict_form(self):
        """The real runtime stores the reviewer's report as its serialized
        JSON text (token-headless-real-format.json), not the embedded object:
        both storage forms must yield byte-identical metrics, not the loud
        'report is not an object' the string shape triggers today."""
        make_runtime(self.home, self.green_events(), jobs=[self.job])
        dict_form = self.run_headless()
        self.assertEqual(dict_form.returncode, 0, dict_form.stderr)
        worker_call(self.runtime, "r1", "job1", role="task_review",
                    blocking=False, serialized=True)
        serialized = self.run_headless()
        self.assertEqual(serialized.returncode, 0, serialized.stderr)
        self.assertEqual(json.loads(serialized.stdout), json.loads(dict_form.stdout))
        self.assertEqual(json.loads(serialized.stdout)["consult_after_red"], 0)

    def test_serialized_blocking_review_counts_red(self):
        """A serialized blocking report gates exactly like the dict form: the
        consult that follows it counts as consult_after_red."""
        make_runtime(self.home, self.green_events(review_blocking=True), jobs=[self.job])
        worker_call(self.runtime, "r1", "job1", role="task_review",
                    blocking=True, serialized=True)
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["consult_after_red"], 1)
        self.assertEqual(metrics["consults"], 2)

    def test_malformed_serialized_report_fails_loudly(self):
        """A report string that is not strict JSON is a changed format: a
        loud non-zero exit, never silently green."""
        make_runtime(self.home, self.green_events(), jobs=[self.job])
        (self.runtime / "calls" / "r1" / "status.json").write_text(
            json.dumps({"state": "finished", "report": "{'complete': true}"}))
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("report", result.stderr)
        self.assertIn("JSON", result.stderr)

    def test_serialized_non_object_report_fails_loudly(self):
        """Serialized but not an object (a JSON array) still fails loudly:
        the gate is only defined for the v2 report object."""
        make_runtime(self.home, self.green_events(), jobs=[self.job])
        (self.runtime / "calls" / "r1" / "status.json").write_text(
            json.dumps({"state": "finished", "report": json.dumps([{"passed": True}])}))
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not an object", result.stderr)

    def test_missing_report_fails_loudly(self):
        """A finished reviewer whose status.json carries no report at all is
        missing gate evidence: loud failure, never a green gate."""
        events = self.green_events()
        (self.runtime / "calls" / "r1" / "status.json").write_text(
            json.dumps({"state": "finished"}))
        make_runtime(self.home, events, jobs=[self.job])
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("report", result.stderr)

    def test_blocking_review_with_exhausted_budget_does_not_count(self):
        events = self.green_events(review_blocking=True)
        # Two auto-fix rounds already spent (budget 2): the failed implementer
        # is resumed twice, the third attempt passes, then the reviewer blocks.
        events[4:6] = [
            (SINCE + 5, "worker_call_finished",
             {"call_id": "w1", "state": "finished", "complete": True, "checks_passed": False}),
            (SINCE + 5.1, "auto_fix", {"job_id": "job1", "round": 1, "reason": "checks"}),
            (SINCE + 5.2, "worker_call_started", {"call_id": "w2", "title": "parse_duration"}),
            (SINCE + 5.3, "worker_call_finished",
             {"call_id": "w2", "state": "finished", "complete": True, "checks_passed": False}),
            (SINCE + 5.4, "auto_fix", {"job_id": "job1", "round": 2, "reason": "checks"}),
            (SINCE + 5.5, "worker_call_started", {"call_id": "w3", "title": "parse_duration"}),
            (SINCE + 5.6, "worker_call_finished",
             {"call_id": "w3", "state": "finished", "complete": True, "checks_passed": True}),
            (SINCE + 6, "worker_call_started", {"call_id": "r1", "title": "parse_duration"}),
        ]
        worker_call(self.runtime, "w2", "job1")
        worker_call(self.runtime, "w3", "job1")
        make_runtime(self.home, events, jobs=[self.job], config={"auto_fix_rounds": 2})
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["consult_after_red"], 0)
        self.assertEqual(metrics["auto_fix"], 2)
        self.assertEqual(metrics["worker_calls"], 4)

    def test_failed_checks_right_before_consult_count(self):
        events = self.green_events()
        # Drop the reviewer: the consult follows a failed implementer check.
        events[4:8] = [
            (SINCE + 5, "worker_call_finished",
             {"call_id": "w1", "state": "finished", "complete": True, "checks_passed": False}),
            (SINCE + 8, "call_started",
             manager_consult(self.runtime, "m2", tokens=(500, 450, 50, 5))),
        ]
        make_runtime(self.home, events, jobs=[self.job])
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["consult_after_red"], 1)

    def test_other_job_events_are_not_counted(self):
        events = self.green_events()
        other = [
            (SINCE + 4.5, "call_started", manager_consult(self.runtime, "mx", tokens=(99, 9, 9, 9))),
            (SINCE + 4.6, "manager_decided", {"job_id": "job2", "stage": 1}),
            (SINCE + 4.7, "auto_fix", {"job_id": "job2", "round": 1, "reason": "checks"}),
            (SINCE + 4.8, "worker_call_started", {"call_id": "wx", "title": "other job"}),
        ]
        worker_call(self.runtime, "wx", "job2")
        make_runtime(self.home, events[:4] + other + events[4:],
                     jobs=[self.job, {"id": "job2", "status": "running", "folder": "/other"}])
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["consults"], 2)
        self.assertEqual(metrics["manager_decided"], 2)
        self.assertEqual(metrics["auto_fix"], 0)
        self.assertEqual(metrics["worker_calls"], 2)
        self.assertEqual(metrics["supervisor_tokens"]["input_tokens"], 1500)

    def test_consult_without_decision_attributed_by_cd(self):
        """A consult that never produced manager_decided (crash or in-flight)
        still belongs to the job through its --cd boundary folder."""
        consult = manager_consult(self.runtime, "m1", folder=self.job["folder"])
        consult["command"] = ["codex", "exec", "--cd", self.job["folder"]]
        make_runtime(self.home, [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "call_started", consult),
        ], jobs=[self.job])
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["consults"], 1)
        self.assertEqual(metrics["supervisor_tokens"]["input_tokens"], 1000)
        self.assertEqual(metrics["manager_decided"], 0)

    def test_wrong_consult_model_fails_loudly(self):
        make_runtime(self.home, [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "call_started", manager_consult(self.runtime, "m1", model="gpt-5.2-mini")),
            (SINCE + 3, "manager_decided", {"job_id": "job1", "stage": 1}),
        ], jobs=[self.job])
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("model", result.stderr)

    def test_unknown_job_fails_loudly(self):
        make_runtime(self.home, [], jobs=[self.job])
        result = self.run_headless(job="nope")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("job", result.stderr.lower())

    def test_replan_resets_the_auto_fix_budget(self):
        """A replan decision resets the auto-fix budget (workflow.decide), so
        a red consult after a replan still counts: the reset is reconstructed
        from the consult's durable decision record, not silently lost."""
        def fail(call_id, at):
            return [(at, "worker_call_started", {"call_id": call_id, "title": "parse_duration"}),
                    (at + 0.1, "worker_call_finished",
                     {"call_id": call_id, "state": "finished", "complete": True,
                      "checks_passed": False})]
        events = [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "call_started", manager_consult(self.runtime, "m1",
                                                         decision=PLAN_DECISION)),
            (SINCE + 3, "manager_decided", {"job_id": "job1", "stage": 1}),
            *fail("w1", SINCE + 4),
            (SINCE + 4.2, "auto_fix", {"job_id": "job1", "round": 1, "reason": "checks"}),
            *fail("w2", SINCE + 4.3),
            (SINCE + 4.5, "auto_fix", {"job_id": "job1", "round": 2, "reason": "checks"}),
            *fail("w3", SINCE + 4.6),
            (SINCE + 4.7, "worker_call_started", {"call_id": "r1", "title": "parse_duration"}),
            (SINCE + 4.8, "worker_call_finished",
             {"call_id": "r1", "state": "finished", "complete": True}),
            (SINCE + 5, "call_started", manager_consult(self.runtime, "m2",
                                                         decision=REPLAN_DECISION)),
            (SINCE + 6, "manager_decided", {"job_id": "job1", "stage": 1}),
            # Replan reset the budget; the next failed check must not look
            # like an exhausted budget when a consult follows it.
            *fail("w4", SINCE + 7),
            (SINCE + 8, "call_started", manager_consult(self.runtime, "m3", tokens=(10, 5, 1, 1),
                                                         decision=APPROVE_DECISION)),
            (SINCE + 9, "manager_decided", {"job_id": "job1", "stage": 1}),
        ]
        for call_id in ("w1", "w2", "w3", "w4"):
            worker_call(self.runtime, call_id, "job1")
        worker_call(self.runtime, "r1", "job1", role="task_review", blocking=True)
        make_runtime(self.home, events, jobs=[self.job], config={"auto_fix_rounds": 2})
        result = self.run_headless()
        self.assertEqual(result.returncode, 0, result.stderr)
        metrics = json.loads(result.stdout)
        self.assertEqual(metrics["consult_after_red"], 1)
        self.assertEqual(metrics["consults"], 3)
        self.assertEqual(metrics["auto_fix"], 2)
        self.assertEqual(metrics["worker_calls"], 5)

    def test_missing_decision_record_fails_loudly(self):
        """A decided consult whose durable decision record is gone cannot be
        budget-reconstructed; that must fail, not silently count as zero."""
        make_runtime(self.home, self.green_events(), jobs=[self.job])
        (self.runtime / "calls" / "m2" / "response.txt").unlink()
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("response.txt", result.stderr)

    def test_unparseable_decision_record_fails_loudly(self):
        events = self.green_events()
        make_runtime(self.home, events, jobs=[self.job])
        (self.runtime / "calls" / "m2" / "response.txt").write_text("the manager said no\n")
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("decision", result.stderr)

    def test_job_without_consult_records_fails_loudly(self):
        """A job with no manager consult records at all is missing evidence:
        never all-zero completed metrics."""
        worker_call(self.runtime, "w1", "job1")
        make_runtime(self.home, [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "worker_call_started", {"call_id": "w1", "title": "parse_duration"}),
            (SINCE + 3, "worker_call_finished",
             {"call_id": "w1", "state": "finished", "complete": True, "checks_passed": True}),
        ], jobs=[dict(self.job, status="completed")])
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("consult", result.stderr)

    def test_decision_without_consult_record_fails_loudly(self):
        make_runtime(self.home, [
            (SINCE + 1, "job_queued", {"job_id": "job1"}),
            (SINCE + 2, "manager_decided", {"job_id": "job1", "stage": 1}),
        ], jobs=[self.job])
        result = self.run_headless()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("consult", result.stderr)


if __name__ == "__main__":
    unittest.main()
