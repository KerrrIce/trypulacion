"""The interactive fix loop (Task 3): one implementer call, the harness's own
stage checks and the independent review, with every failure fed back to the
same worker conversation until the fix rounds run out.

drive() runs in-process against a scripted fake WorkerCalls here; the
end-to-end CLI loop tests with the real detached driver are in
tests/test_worker.py (host-only, like every detached-runner test).
"""
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from pathlib import Path

# The sibling test module is a plain top-level module, importable however this
# suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.contract import OUTER_HOST_EVIDENCE
from agent_harness.folder import Folder
from agent_harness.loops import FixLoops
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

from test_worker import STAGE, FolderTestCase, git


def report_of(**extra):
    """A worker report as the detached runner stores it: JSON text."""
    report = {"summary": "did the work", "complete": True, "status": "done", "checks": [],
              "risks": "none"}
    report.update(extra)
    return json.dumps(report)


def ok(after=None, **extra):
    """A finished call whose work is complete and whose checks passed."""
    return {"state": "finished", "report": report_of(), "checks_passed": True, "after": after, **extra}


def checks_failed(*commands):
    """A finished call the harness checks failed, with each failure's tail."""
    items = [{"command": command, "exit_code": 1, "passed": False, "timed_out": False,
              "seconds": 0.1, "tail": f"{command}: No such file or directory"} for command in commands]
    return {"state": "finished", "report": report_of(), "checks_passed": False,
            "harness_checks": items, "after": None}


def blocking(severity, path, spec="pass", quality="pass"):
    """A finished review with one finding; it blocks only for critical or
    important severity (review_passes decides)."""
    return {"state": "finished", "report": review_report(spec, quality, [
        {"severity": severity, "file": path, "evidence": "wrong here", "recommendation": "fix it"}]),
        "checks_passed": True, "after": None}


def passing(spec="pass", quality="pass"):
    return {"state": "finished", "report": review_report(spec, quality, []),
            "checks_passed": True, "after": None}


def review_report(spec, quality, findings, checks=None):
    return report_of(spec_verdict=spec, quality_verdict=quality, reviewed_base="b" * 40,
                     reviewed_head="h" * 40, findings=findings,
                     checks=[{"command": "rev", "passed": True, "evidence": "ok"}]
                     if checks is None else checks)


def outer_host_check(command):
    """A reviewer check the worker's sandbox can never run, exactly as the
    worker contract defines it (issue 035: evidence OUTER_HOST_EVIDENCE)."""
    return {"command": command, "passed": False, "evidence": OUTER_HOST_EVIDENCE}


def needs_context(question="Which spec section applies?"):
    """A report that stopped for the manager: never complete."""
    return {"state": "finished", "report": report_of(complete=False, status="needs_context",
                                                     questions=[question]),
            "checks_passed": None, "after": None}


def ocr_result(**extra):
    """A version-1 OCR review result as the controllers record it."""
    result = {"backend": "ocr", "model": "glm-5.3", "reviewed_base": "b" * 40,
              "reviewed_head": "h" * 40, "reviewed_tree": "t" * 40,
              "complete": True,
              "coverage": {"complete": True, "files": {}, "source": "summary counts",
                           "reason": None},
              "findings": [], "quality_verdict": "pass",
              "artifacts": {"raw_output": "/scratch/result.json"}, "failure": None}
    result.update(extra)
    return result


def ocr_blocking(severity="critical", path="a.py", line=3):
    """A complete OCR review with one blocking finding (file:line kept)."""
    return ocr_result(quality_verdict="fail", findings=[
        {"severity": severity, "file": path, "line_start": line, "line_end": line,
         "category": "bug", "evidence": "wrong here", "recommendation": "fix it"}])


class FakeWorkers:
    """A scripted WorkerCalls stand-in for drive(): start() and resume() pop
    the next scripted call status, review() the next scripted review, and
    resume(), review() and stop() record their arguments. A finished call
    without a scripted `after` gets a real throwaway snapshot when it is first
    awaited, exactly as the detached runner records one; scripted refusals
    (folder_busy, worker_drained, ...) are returned by resume() unchanged."""

    def __init__(self, root, repo):
        self.root, self.repo = root, repo
        self.scratch_root = root / "scratch"
        self.cfg = types.SimpleNamespace(auto_fix_rounds=2, integration_mode="legacy")
        self.home = root / "home"
        self.events = []
        self.store = types.SimpleNamespace(root=root / "runtime", event=self._event)
        self.calls, self.reviews, self.ocr_results = [], [], []
        self.refusals, self.start_refusal = [], None
        self.statuses = {}
        self.starts, self.resumed, self.reviewed, self.stopped = [], [], [], []
        self.on_wait = None
        self.serial = 0

    def _event(self, kind, **data):
        self.events.append((kind, data))

    def _next_id(self):
        self.serial += 1
        return f"{self.serial:012x}"

    def _spawn(self, scripted):
        ident = self._next_id()
        status = dict(scripted)
        status.setdefault("state", "finished")
        status["call_id"] = ident
        self.statuses[ident] = status
        return {"status": "started", "call_id": ident, "folder": str(self.repo), "base": "f" * 40}

    def start(self, folder, stage, tools=None, requires=(), cwd=None, grants=(), mode=None,
              runtime=None, **extra):
        self.starts.append({"folder": str(folder), "stage": stage, "tools": tools, "requires": requires,
                            "cwd": cwd, "grants": grants, "mode": mode, "runtime": runtime})
        if self.start_refusal is not None:
            return self.start_refusal
        assert self.calls, "no scripted call left"
        return self._spawn(self.calls.pop(0))

    def resume(self, call_id, note="", **extra):
        self.resumed.append((call_id, note, extra))
        if self.refusals:
            return self.refusals.pop(0)
        assert self.calls, "no scripted call left"
        return self._spawn(self.calls.pop(0))

    def review(self, call_id, specification, *, final=False, base_call=None, skills=None,
               runtime=None, backend=None):
        self.reviewed.append({"call_id": call_id, "spec": specification, "base_call": base_call,
                              "final": final, "backend": backend})
        if (backend or "pi") == "ocr":
            assert self.ocr_results, "no scripted OCR result left"
            result = self.ocr_results.pop(0)
            review_id = self._next_id()
            self.statuses[review_id] = {"call_id": review_id, "state": "finished",
                                        "report": json.dumps(result), "backend": "ocr"}
            return {"status": "reviewed" if result.get("complete") else "held",
                    "backend": "ocr", "review_id": review_id, "result": result}
        assert self.reviews, "no scripted review left"
        return self._spawn(self.reviews.pop(0))

    def wait(self, call_id, timeout):
        status = self.statuses[call_id]
        if status.get("state") == "finished" and status.get("after") is None:
            status["after"] = Folder(self.repo).snapshot(
                None, f"fake after {call_id}", self.scratch_root / call_id)
        if self.on_wait:
            self.on_wait(call_id, status)
        return dict(status)

    def status(self, call_id):
        return dict(self.statuses[call_id])

    def stop(self, call_id):
        self.stopped.append(call_id)
        status = self.statuses[call_id]
        running = status.get("state") in ("starting", "running")
        if running:
            status["state"] = "stopped"
        return {"call_id": call_id, "state": status["state"], "signalled": running}

    def show(self, call_id, diff=False, trace=0):
        return f"(digest of call {call_id})"

    def alive(self, pid, ident):
        return bool(pid)


class FixLoopTests(FolderTestCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeWorkers(self.root, self.repo)
        self.loops = FixLoops(self.fake)
        self.spawned = []
        self.loops._spawn_driver = self._stub_driver
        self.spec = self.root / "approved.md"
        self.spec.write_text("The greeting work, approved.\n")

    def _stub_driver(self, loop_id, log):
        self.spawned.append(loop_id)
        return None

    def run_loop(self, calls, reviews=(), review=True, rounds=2):
        """Start a loop against the fake (driver spawn stubbed) and drive it."""
        self.fake.calls, self.fake.reviews = list(calls), list(reviews)
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers" if review else "legacy",
                                   review_spec=self.spec if review else None, rounds=rounds)
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(self.spawned, [started["loop_id"]])
        return self.loops.drive(started["loop_id"])

    def test_no_task_review_keeps_check_fix_rounds(self):
        self.fake.calls = [checks_failed("false"), ok()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1, group="batch", task="one",
                                   task_review=False)
        result = self.loops.drive(started["loop_id"])
        self.assertEqual(result["state"], "passed")
        self.assertEqual(len(self.fake.resumed), 1)
        self.assertEqual(self.fake.reviewed, [])

    def test_checks_fail_then_pass(self):
        loop = self.run_loop(calls=[checks_failed("cat x.txt"), ok()], review=False)
        self.assertEqual(loop["state"], "passed")
        self.assertEqual(loop["rounds_used"], 1)
        self.assertEqual([round["fed_back"] for round in loop["rounds"]], ["checks", None])
        self.assertIn("cat x.txt", self.fake.resumed[0][1])
        self.assertIn("$ cat x.txt (exit 1)", self.fake.resumed[0][1])
        self.assertIn("Do not weaken", self.fake.resumed[0][1])
        self.assertNotIn("runtime", self.fake.resumed[0][2])  # resume keeps the call's own runtime

    def test_review_blocking_then_pass(self):
        loop = self.run_loop(calls=[ok(), ok()], reviews=[blocking("important", "a.py"), passing()])
        self.assertEqual(loop["state"], "passed")
        self.assertEqual(loop["rounds_used"], 1)
        self.assertIn("a.py", self.fake.resumed[0][1])
        self.assertIn("Do not weaken", self.fake.resumed[0][1])
        self.assertEqual(self.fake.resumed[0][0], loop["rounds"][0]["implementer_call"])
        self.assertEqual(self.fake.reviewed[1]["base_call"], loop["first_call"])  # cumulative

    def test_minor_findings_pass(self):
        loop = self.run_loop(calls=[ok()], reviews=[blocking("minor", "a.py")])
        self.assertEqual(loop["state"], "passed")
        self.assertEqual(self.fake.resumed, [])
        self.assertFalse(loop["rounds"][0]["blocking"])

    def test_outer_host_only_checks_end_the_loop_for_the_manager(self):
        # Issue 035: a pass/pass review whose only failed checks are
        # outer-host-only can never be fixed inside the sandbox, so the loop
        # must not resume the implementer — it ends needs_manager naming the
        # commands, and the manager runs them on the outer host.
        review = {"state": "finished", "checks_passed": True, "after": None,
                  "report": review_report("pass", "pass", [], checks=[
                      outer_host_check("python3 -m unittest tests.test_worker"),
                      outer_host_check("python3 -m unittest tests.test_hooks")])}
        loop = self.run_loop(calls=[ok()], reviews=[review])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("outer-host checks need the manager", loop["reason"])
        self.assertIn("tests.test_worker", loop["reason"])
        self.assertIn("tests.test_hooks", loop["reason"])
        self.assertEqual(self.fake.resumed, [])   # no worker round wasted
        self.assertEqual(loop["rounds_used"], 0)
        self.assertEqual(len(loop["rounds"]), 1)  # ended after round 1

    def test_outer_host_checks_stay_out_of_the_resume_note(self):
        # Issue 035: a real failed check next to an outer-host-only one still
        # resumes the implementer, but the note leaves out the check no
        # sandboxed worker could run.
        review = {"state": "finished", "checks_passed": True, "after": None,
                  "report": review_report("pass", "pass", [], checks=[
                      outer_host_check("python3 -m unittest tests.test_worker"),
                      {"command": "python3 -m unittest tests.test_fix_loop",
                       "passed": False, "evidence": "exit 1: one failure"}])}
        loop = self.run_loop(calls=[ok(), ok()], reviews=[review, passing()])
        self.assertEqual(loop["state"], "passed")
        self.assertEqual(loop["rounds_used"], 1)
        note = self.fake.resumed[0][1]
        self.assertIn("tests.test_fix_loop", note)   # the actionable check is fed back
        self.assertNotIn("tests.test_worker", note)  # the outer-host-only one is not

    def test_rounds_exhausted(self):
        loop = self.run_loop(calls=[ok()] * 3, reviews=[blocking("critical", "a.py")] * 3, rounds=2)
        self.assertEqual((loop["state"], len(self.fake.resumed), len(self.fake.reviewed)),
                         ("needs_manager", 2, 3))
        self.assertIn("fix rounds used up", loop["reason"])
        self.assertEqual(loop["rounds_used"], 2)
        self.assertTrue(all(round["blocking"] for round in loop["rounds"]))

    def test_zero_rounds_reviews_once(self):
        loop = self.run_loop(calls=[ok()], reviews=[blocking("critical", "a.py")], rounds=0)
        self.assertEqual(loop["state"], "needs_manager")
        self.assertEqual((len(self.fake.resumed), len(self.fake.reviewed)), (0, 1))
        self.assertIn("fix rounds used up", loop["reason"])

    def test_worker_needs_context_ends_loop(self):
        loop = self.run_loop(calls=[needs_context()], reviews=[blocking("critical", "a.py")])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("needs_context", loop["reason"])
        self.assertEqual(self.fake.reviewed, [])  # no review started

    def test_reviewer_needs_context_ends_loop(self):
        loop = self.run_loop(calls=[ok()], reviews=[needs_context("Which spec section?")])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("needs_context", loop["reason"])
        self.assertEqual(self.fake.resumed, [])

    def test_failed_call_ends_loop(self):
        failed = {"state": "failed", "report": None,
                  "failure": {"kind": "error", "message": "worker blew up", "reset_at": None}}
        loop = self.run_loop(calls=[failed, ok()], reviews=[blocking("critical", "a.py")])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertEqual(loop["failure"], failed["failure"])  # carried into the loop record
        self.assertEqual(self.fake.reviewed, [])

    def test_exhausted_report_repair_ends_the_loop_for_the_manager(self):
        # Recovery Task 1: a call whose one report repair was attempted without
        # a valid report is never resumed as implementation by the loop.
        exhausted = {"state": "failed", "report": None,
                     "failure": {"kind": "error", "reset_at": None,
                                 "message": "RoleReportError: report repair failed: the corrected "
                                            "report is still invalid: Expecting value"},
                     "report_repair": {"attempted": True, "succeeded": False,
                                       "validation_error": "Expecting value",
                                       "session": "/kept/session.jsonl",
                                       "before_tree": "t1", "after_tree": "t1"}}
        loop = self.run_loop(calls=[exhausted, ok()], review=False)
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("report repair", loop["reason"])
        self.assertIn("manager", loop["reason"])
        self.assertEqual(self.fake.resumed, [])  # never continued as implementation
        self.assertEqual(loop["failure"]["kind"], "error")

    def test_drained_resume_keeps_reset_at(self):
        reset = time.time() + 600
        self.fake.refusals = [{"status": "worker_drained", "reset_at": reset,
                               "next": "Wait for the reset"}]
        loop = self.run_loop(calls=[checks_failed("cat x.txt"), ok()], review=False)
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("worker_drained", loop["reason"])
        self.assertEqual(loop["failure"]["reset_at"], reset)

    def test_folder_busy_ends_loop(self):
        # Review Focus 4: another session's call in the gap between rounds.
        self.fake.refusals = [{"status": "folder_busy", "holder": {"job": "j1"},
                               "next": "wait for it"}]
        loop = self.run_loop(calls=[ok(), ok()], reviews=[blocking("critical", "a.py")])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("folder_busy", loop["reason"])
        self.assertEqual(len(self.fake.resumed), 1)  # ended, not retried forever
        # every call ID so far stays in the record for the manager to continue by hand
        self.assertEqual([round["implementer_call"] for round in loop["rounds"]],
                         [loop["first_call"]])

    def test_folder_changed_ends_before_review(self):
        after = Folder(self.repo).snapshot(None, "call after", self.root / "scratch" / "a1")
        (self.repo / "manager-edit.txt").write_text("touched while the loop ran\n")
        loop = self.run_loop(calls=[ok(after=after)], reviews=[blocking("critical", "a.py")])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("folder changed during the loop", loop["reason"])
        self.assertEqual(self.fake.reviewed, [])

    def test_relative_review_spec_is_resolved_before_dispatch(self):
        # harness_issues/015: the detached driver runs from PACKAGE_ROOT, so a
        # relative --review-spec must be resolved to an absolute path at start,
        # before dispatch, and that resolved path is what reaches review().
        spec = self.root / "approved.md"
        spec.write_text("The greeting work, approved.\n")
        before = os.getcwd()
        os.chdir(self.root)  # the manager starts from the project folder
        try:
            self.fake.calls, self.fake.reviews = [ok()], [passing()]
            started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                       review_spec=Path("approved.md"), rounds=1)
            self.assertEqual(started["status"], "started", started)
        finally:
            os.chdir(self.repo)  # ... and the driver runs from another cwd
        try:
            loop = self.loops.drive(started["loop_id"])
            self.assertEqual(loop["state"], "passed", loop.get("reason"))
            recorded = self.fake.reviewed[0]["spec"]
            self.assertEqual(recorded, str(spec))          # absolute, not cwd-relative
            self.assertEqual(Path(recorded).read_text(), spec.read_text())  # opens from any cwd
            self.assertEqual(self.loops.load(started["loop_id"])["review_spec"], str(spec))
        finally:
            os.chdir(before)

    def test_pending_stop_beats_a_checks_only_pass(self):
        # harness_issues/015: a stop recorded before drive() must not turn into
        # `passed` just because the call had already finished (no-review path).
        self.fake.calls = [ok()]
        started = self.loops.start(self.repo, {**STAGE, "checks": ["true"]}, ["read"],
                                   review_spec=None, rounds=1)
        self.loops.save(started["loop_id"], stop_requested=True)
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual((loop["state"], loop["reason"]), ("stopped", "Stopped by the manager"))
        self.assertEqual([round["implementer_call"] for round in loop["rounds"]],
                         [started["call_id"]])  # call IDs preserved

    def test_pending_stop_beats_a_finished_call_and_review(self):
        # The same stop, with a review spec: neither success nor a review may
        # follow a pending stop, and the actually active call is stopped.
        self.fake.calls, self.fake.reviews = [ok()], [passing()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1)
        implementer = started["call_id"]

        def on_wait(call_id, status):
            if call_id != implementer:  # the reviewer just finished
                self.loops.save(started["loop_id"], stop_requested=True)

        self.fake.on_wait = on_wait
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual(loop["state"], "stopped")
        review_call = loop["rounds"][0]["review_call"]
        self.assertTrue(review_call)
        self.assertIn(review_call, self.fake.stopped)      # the active reviewer is stopped
        self.assertEqual(loop["first_call"], implementer)  # IDs preserved for the manager

    def test_stop_during_the_freshness_check_blocks_the_review(self):
        # harness_issues/017 review finding: a stop recorded while the folder
        # freshness check runs must still prevent the review dispatch.
        self.fake.calls, self.fake.reviews = [ok()], [passing()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1)

        def folder_unchanged(record, status):
            self.loops.save(started["loop_id"], stop_requested=True)  # mid-check
            return False

        self.loops._folder_changed = folder_unchanged
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual((loop["state"], loop["reason"]),
                         ("stopped", "Stopped by the manager"))
        self.assertEqual(self.fake.reviewed, [])  # zero review calls
        self.assertIn(started["call_id"], self.fake.stopped)
        self.assertEqual(loop["first_call"], started["call_id"])  # IDs preserved

    def test_stop_request_stops_current_call(self):
        self.fake.calls = [{"state": "running", "report": None}]
        started = self.loops.start(self.repo, STAGE, ["read"], review_spec=None, rounds=2)
        loop_id = started["loop_id"]
        self.fake.on_wait = lambda call_id, status: self.loops.save(loop_id, stop_requested=True)
        loop = self.loops.drive(loop_id)
        self.assertEqual(loop["state"], "stopped")
        self.assertEqual(self.fake.stopped, [started["call_id"]])
        self.assertIn("Stopped by the manager", loop["reason"])

    def test_stop_response_is_truthful_when_the_driver_ends_the_loop_first(self):
        # 019 Finding 1: the driver can end the loop inside stop()'s window
        # (after its record load, before its return); the response must not
        # claim `running` from that stale load.
        self.fake.calls = [{"state": "running", "report": None}]
        started = self.loops.start(self.repo, STAGE, ["read"], review_spec=None, rounds=2)
        loop_id = started["loop_id"]
        real_stop = self.fake.stop

        def stop_and_finish_the_loop(call_id):
            # The driver ends the loop while stop() is between its record
            # load and its return.
            self.loops._finish(loop_id, self.loops.load(loop_id), "needs_manager",
                               "worker call ended needs_manager")
            return real_stop(call_id)

        self.fake.stop = stop_and_finish_the_loop
        response = self.loops.stop(loop_id)
        self.assertEqual(response["loop_id"], loop_id)
        self.assertEqual(response["state"], "needs_manager")  # the record's real state
        self.assertEqual(self.loops.load(loop_id)["state"], "needs_manager")

    def test_stop_timeout_names_a_call_left_active(self):
        # 019 Finding 2: when the 30 s stop deadline hits with the call still
        # ACTIVE (it ignored the stop), the loop record must say so instead
        # of a bare "Stopped by the manager" with no failure.
        self.fake.calls = [{"state": "running", "report": None}]
        started = self.loops.start(self.repo, STAGE, ["read"], review_spec=None, rounds=2)
        loop_id = started["loop_id"]
        self.fake.on_wait = lambda call_id, status: self.loops.save(loop_id, stop_requested=True)

        def ignoring_the_stop(call_id):
            self.fake.stopped.append(call_id)
            return {"call_id": call_id, "state": "running", "signalled": True}

        self.fake.stop = ignoring_the_stop
        clock = iter([0.0, 1000.0])  # the 30 s deadline is reached at once
        with mock.patch("agent_harness.loops.time.monotonic", lambda: next(clock, 1000.0)):
            loop = self.loops.drive(loop_id)
        self.assertEqual(loop["state"], "stopped")
        self.assertIn("stop timeout", loop["reason"])
        self.assertIn(started["call_id"], loop["reason"])
        self.assertIn("running", loop["reason"])
        self.assertEqual(loop["failure"]["kind"], "stop_timeout")
        self.assertIn(started["call_id"], loop["failure"]["message"])

    def test_start_forwards_the_runtime_override(self):
        # The CLI's public --runtime override reaches the loop's first call;
        # the plan's signature omits runtime, so this pins the forwarding.
        self.fake.calls = [ok()]
        started = self.loops.start(self.repo, {**STAGE, "checks": ["true"]}, ["read"],
                                   review_spec=None, rounds=1, runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(self.fake.starts[0]["runtime"], "jcode")
        self.assertEqual(self.loops.drive(started["loop_id"])["state"], "passed")

    def test_a_refused_first_call_starts_no_loop(self):
        self.fake.start_refusal = {"status": "needs_setup", "reason": "memory grant missing"}
        result = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                  review_spec=self.spec, rounds=2)
        self.assertEqual(result["status"], "needs_setup")
        self.assertNotIn("loop_id", result)
        self.assertEqual(list((self.fake.store.root / "loops").glob("*/loop.json")), [])

    def test_review_spec_requires_integrated_mode(self):
        with self.assertRaisesRegex(ValueError, "superpowers"):
            self.loops.start(self.repo, STAGE, ["read"], mode="legacy",
                             review_spec=self.spec, rounds=1)
        self.assertEqual(self.fake.starts, [])

    def test_rounds_are_validated(self):
        for rounds in (-1, 6):
            with self.assertRaises(ValueError, msg=str(rounds)):
                self.loops.start(self.repo, STAGE, ["read"], review_spec=None, rounds=rounds)

    def test_loop_record_and_events(self):
        loop = self.run_loop(calls=[ok()], reviews=[blocking("critical", "a.py")], rounds=1)
        stored = self.loops.load(loop["loop_id"])
        self.assertEqual(stored["state"], "needs_manager")
        self.assertEqual(stored["rounds_allowed"], 1)
        self.assertEqual(stored["first_call"], stored["rounds"][0]["implementer_call"])
        self.assertEqual(stored["rounds"][0]["spec_verdict"], "pass")
        self.assertEqual(stored["rounds"][0]["quality_verdict"], "pass")
        self.assertTrue(stored["rounds"][0]["blocking"])
        self.assertIsNotNone(stored["ended_at"])
        kinds = [kind for kind, _ in self.fake.events]
        self.assertIn("loop_started", kinds)
        self.assertIn("loop_ended", kinds)

    def test_show_renders_the_loop_digest(self):
        loop = self.run_loop(calls=[ok()], reviews=[passing()])
        text = self.loops.show(loop["loop_id"])
        self.assertIn("passed", text)
        self.assertIn("0 of 2", text)
        self.assertIn(loop["first_call"], text)               # the rounds table
        self.assertIn(f"(digest of call {loop['current_call']})", text)
        self.assertIn("spec: pass", text)                     # the last review's verdicts
        self.assertNotIn("diff --git", text)                  # no diff without --diff

    def test_is_loop_tells_loops_from_calls(self):
        loop = self.run_loop(calls=[ok()], review=False)
        self.assertTrue(self.loops.is_loop(loop["loop_id"]))
        self.assertFalse(self.loops.is_loop("0123456789ab"))
        self.assertFalse(self.loops.is_loop("not-an-id"))


class OcrFixLoopTests(FolderTestCase):
    """Task 8b: the fix loop's review step under the OCR backend — recorded
    at creation, kept on resume, gate semantics from the version-1 result."""

    def setUp(self):
        super().setUp()
        self.fake = FakeWorkers(self.root, self.repo)
        self.fake.cfg = types.SimpleNamespace(auto_fix_rounds=2,
                                              integration_mode="superpowers",
                                              review_backend="ocr")
        self.loops = FixLoops(self.fake)
        self.spawned = []
        self.loops._spawn_driver = self._stub_driver
        self.spec = self.root / "approved.md"
        self.spec.write_text("The greeting work, approved.\n")

    def _stub_driver(self, loop_id, log):
        self.spawned.append(loop_id)
        return None

    def run_loop(self, calls, results, rounds=2, backend=None):
        if backend is not None:
            self.fake.cfg.review_backend = backend
        self.fake.calls, self.fake.ocr_results = list(calls), list(results)
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=rounds)
        self.assertEqual(started["status"], "started", started)
        return self.loops.drive(started["loop_id"])

    def test_backend_is_recorded_at_creation_and_survives_a_config_flip(self):
        loop = self.run_loop(calls=[ok()], results=[ocr_result()])
        self.assertEqual(loop["backend"], "ocr")
        self.assertEqual(self.fake.reviewed[0]["backend"], "ocr")
        # the loop's first review still dispatches to the RECORDED backend
        # after the profile flips to pi mid-run (between creation and drive)
        self.fake.calls, self.fake.ocr_results = [ok()], [ocr_result()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1)
        self.assertEqual(self.loops.load(started["loop_id"])["backend"], "ocr")
        self.fake.cfg.review_backend = "pi"  # the profile flips mid-run
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual(loop["state"], "passed", loop.get("reason"))
        self.assertEqual(self.fake.reviewed[1]["backend"], "ocr")

    def test_default_backend_stays_pi_and_is_recorded(self):
        self.fake.cfg.review_backend = "pi"
        self.fake.calls, self.fake.reviews = [ok()], [passing()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1)
        self.assertEqual(self.loops.load(started["loop_id"])["backend"], "pi")
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual(loop["state"], "passed")

    def test_a_passing_ocr_round_passes_with_specification_acceptance_pending(self):
        loop = self.run_loop(calls=[ok()], results=[ocr_result()])
        self.assertEqual(loop["state"], "passed")
        self.assertIn("specification acceptance pending", loop["reason"])
        self.assertEqual(self.fake.resumed, [])
        round = loop["rounds"][0]
        self.assertEqual(round["backend"], "ocr")
        self.assertIsNone(round["spec_verdict"])  # never synthesized from OCR
        self.assertEqual(round["quality_verdict"], "pass")
        self.assertFalse(round["blocking"])
        digest = self.loops.show(loop["loop_id"])
        self.assertIn("specification acceptance: manager", digest)
        self.assertIn("backend: ocr", digest)
        self.assertIn("quality: pass", digest)

    def test_blocking_ocr_findings_feed_back_exactly_like_pi_findings(self):
        loop = self.run_loop(calls=[ok(), ok()], results=[ocr_blocking(), ocr_result()])
        self.assertEqual(loop["state"], "passed", loop.get("reason"))
        self.assertEqual(loop["rounds_used"], 1)
        note = self.fake.resumed[0][1]
        self.assertIn("[critical] a.py:3", note)
        self.assertIn("quality: fail", note)
        self.assertIn("Do not weaken", note)

    def test_unknown_completeness_holds_never_passes_and_never_feeds_back(self):
        held = ocr_result(complete=False, quality_verdict="unknown",
                          coverage={"complete": False, "files": {}, "source": "unknown",
                                    "reason": "no per-file completion"},
                          failure={"kind": "unknown_coverage",
                                   "message": "no per-file completion"})
        loop = self.run_loop(calls=[ok(), ok()], results=[held, ocr_result()], rounds=2)
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("held for the manager", loop["reason"])
        self.assertEqual(loop["failure"]["kind"], "unknown_coverage")
        self.assertEqual(self.fake.resumed, [])   # a hold is never a worker round
        self.assertEqual(loop["rounds_used"], 0)

    def test_blocking_ocr_findings_respect_the_round_limits(self):
        loop = self.run_loop(calls=[ok()], results=[ocr_blocking()], rounds=0)
        self.assertEqual(loop["state"], "needs_manager")
        self.assertIn("fix rounds used up", loop["reason"])
        self.assertEqual(self.fake.resumed, [])

    def test_a_refused_ocr_review_holds_the_loop(self):
        self.fake.calls = [ok()]
        self.fake.ocr_results = []  # nothing scripted: the fake refuses
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1)
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertEqual(self.fake.resumed, [])


class OcrLoopEndToEndTests(FolderTestCase):
    """The loop's review step against the REAL OCR controller path, driven by
    8a's fake `ocr` binary (still no LLM call): prepare → run → normalize →
    the version-1 gate."""

    def setUp(self):
        super().setUp()
        from test_ocr_reviewer import install_fake_ocr
        self.cfg = types.SimpleNamespace(
            auto_fix_rounds=2, integration_mode="superpowers", review_backend="ocr",
            ocr_bin=str(install_fake_ocr(self.root / "bin", preview=[])),
            ocr_provider="z-ai-coding", ocr_model="glm-5.3", ocr_effort="high",
            ocr_timeout_minutes=15, ocr_token_budget=0)
        self.fake = OcrLoopWorkers(self.root, self.repo, self.cfg)
        self.loops = FixLoops(self.fake)
        self.loops._spawn_driver = lambda loop_id, log: None
        self.spec = self.root / "approved.md"
        self.spec.write_text("The greeting work, approved.\n")

    def test_the_loop_runs_the_fake_ocr_end_to_end_and_passes(self):
        self.fake.calls = [ok()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=1)
        self.assertEqual(started["status"], "started", started)
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual(loop["state"], "passed", loop.get("reason"))
        record = self.fake.ocr_reviews[0]
        self.assertEqual((record["backend"], record["status"]), ("ocr", "reviewed"))
        self.assertTrue(record["result"]["complete"])
        self.assertEqual(record["result"]["quality_verdict"], "pass")
        # the raw run and normalized result landed beside the package
        beside = Path(record["artifacts"]["result_record"])
        self.assertTrue(beside.is_file())

    def test_an_incomplete_fake_result_holds_the_loop(self):
        from test_ocr_reviewer import FIXTURES
        (self.root / "bin" / "result.json").write_text(
            (FIXTURES / "result_unknown_coverage.json").read_text())
        self.fake.calls = [ok(), ok()]
        started = self.loops.start(self.repo, STAGE, ["read"], mode="superpowers",
                                   review_spec=self.spec, rounds=2)
        loop = self.loops.drive(started["loop_id"])
        self.assertEqual(loop["state"], "needs_manager")
        self.assertEqual(loop["failure"]["kind"], "unknown_coverage")
        self.assertEqual(self.fake.resumed, [])


class OcrLoopWorkers(FakeWorkers):
    """FakeWorkers whose review() runs the real OCR controller path
    (reviewers.run_review with 8a's fake binary) against real snapshots."""

    def __init__(self, root, repo, cfg):
        super().__init__(root, repo)
        self.cfg = cfg
        self.ocr_reviews = []
        self.base_commit = None

    def _spawn(self, scripted):
        if self.base_commit is None:
            self.base_commit = Folder(self.repo).snapshot(
                None, "ocr loop base", self.scratch_root / "loop-base")
        return super()._spawn(scripted)

    def review(self, call_id, specification, *, final=False, base_call=None, skills=None,
               runtime=None, backend=None):
        from agent_harness.plugins.ocr import reviewers
        self.reviewed.append({"call_id": call_id, "spec": specification,
                              "base_call": base_call, "final": final, "backend": backend})
        assert (backend or "pi") == "ocr", "the loop must pass its recorded backend"
        status = self.statuses[call_id]
        package = {"folder": str(self.repo), "base": self.base_commit,
                   "head": status["after"],
                   "approved_spec": {"path": str(specification),
                                     "text": Path(specification).read_text(),
                                     "sha256": "0" * 64},
                   "task": {"title": STAGE["title"], "task": STAGE["task"],
                            "acceptance": STAGE["acceptance"], "checks": []}}
        record = reviewers.run_review(
            package, self.cfg, self.scratch_root / f"ocr-{call_id}",
            artifacts_dir=self.store.root / "review-packages" / "interactive",
            ident=f"loop-{call_id}")
        review_id = self._next_id()
        self.statuses[review_id] = {"call_id": review_id, "state": "finished",
                                    "report": json.dumps(record["result"]),
                                    "backend": "ocr"}
        self.ocr_reviews.append(record)
        return {"status": record["status"], "backend": "ocr", "review_id": review_id,
                "result": record["result"]}


class LoopCliTests(FolderTestCase):
    """The CLI routing of `worker wait/show/stop` between loops and calls,
    rendered from recorded files like ShowDigestTests: no sandbox needed, so
    it also runs inside the worker boundary."""

    BASE, AFTER = "b" * 40, "c" * 40

    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        Config(profile="manager").save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        self.loops = FixLoops(self.workers)

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def record_call(self, call_id, report=None, role=None):
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(self.repo), "stage": {**STAGE, **({"role": role} if role else {})},
             "tools": ["read"], "writable_paths": [], "cwd": str(self.repo), "base": self.BASE,
             "created_at": time.time()}))
        self.workers.write_status(call_dir, state="finished", created_at=time.time(),
                                  report=None if report is None else json.dumps(report),
                                  after=self.AFTER, finished_at=time.time())
        return call_id

    def record_loop(self, loop_id, state, current, review=None, reason=None, driver_pid=None):
        (self.store.root / "loops" / loop_id).mkdir(parents=True)
        self.loops._save({"loop_id": loop_id, "folder": str(self.repo), "review_spec": None,
                          "rounds_allowed": 2, "rounds_used": 0, "first_call": current,
                          "first_base": self.BASE, "current_call": current,
                          "rounds": [{"round": 1, "implementer_call": current, "checks_passed": True,
                                      "review_call": review, "spec_verdict": "pass",
                                      "quality_verdict": "pass", "blocking": False,
                                      "fed_back": None}],
                          "state": state, "reason": reason, "failure": None,
                          "driver_pid": driver_pid, "stop_requested": False,
                          "created_at": time.time(), "ended_at": time.time()})
        return loop_id

    def cli(self, *argv):
        import contextlib
        import io
        from agent_harness import cli as cli_module
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli_module.main(["--home", str(self.home), *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_cli_routes_wait_show_and_stop_to_loops(self):
        review = self.record_call("210987654321", report={
            "summary": "reviewed", "complete": True, "status": "done", "risks": "",
            "checks": [{"command": "rev", "passed": True, "evidence": "ok"}],
            "spec_verdict": "pass", "quality_verdict": "pass", "findings": []}, role="task_review")
        call = self.record_call("0123456789ab", report={
            "summary": "Created greeting", "complete": True, "status": "done", "risks": "none",
            "checks": [{"command": "cat greeting.txt", "passed": True, "evidence": "hello"}]})
        loop = self.record_loop("abcdef123456", "passed", call, review=review)
        code, out = self.cli("worker", "show", loop)
        self.assertEqual(code, 0)
        self.assertIn(f"loop {loop}: passed", out)
        self.assertIn("rounds: 0 of 2 used", out)
        self.assertIn(call, out)                    # the rounds table
        self.assertIn("Created greeting", out)     # the last implementer digest
        self.assertIn("spec: pass", out)           # the last review's verdicts
        code, out = self.cli("worker", "show", loop, "--json")
        self.assertEqual((code, json.loads(out)["state"]), (0, "passed"))
        code, out = self.cli("worker", "wait", loop, "--timeout", "0")
        self.assertEqual((code, json.loads(out)["state"]), (0, "passed"))
        code, out = self.cli("worker", "wait", loop, "--timeout", "0", "--show")
        self.assertEqual(code, 0)
        self.assertIn(f"loop {loop}: passed", out)
        code, out = self.cli("worker", "stop", loop)
        self.assertEqual((code, json.loads(out)["signalled"]), (0, False))  # already ended
        # The hidden driver subcommand parses and is a no-op on an ended loop.
        code, out = self.cli("worker", "_loop", loop)
        self.assertEqual((code, out), (0, ""))
        # A call ID never routes to the loop path.
        code, out = self.cli("worker", "show", call)
        self.assertEqual(code, 0)
        self.assertNotIn(f"loop {call}", out)

    def test_cli_wait_exit_2_while_the_loop_runs(self):
        call = self.record_call("0123456789ab")
        loop = self.record_loop("abcdef123456", "running", call)
        code, out = self.cli("worker", "wait", loop, "--timeout", "0")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["state"], "running")
        code, out = self.cli("worker", "wait", loop, "--timeout", "0", "--show")
        self.assertEqual((code, json.loads(out)["state"]), (2, "running"))  # no digest while running


class AutoFixRoundsConfigTests(unittest.TestCase):
    """Config.auto_fix_rounds: default 2, allowed 0-5 (Task 3)."""

    def save(self, **fields):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)  # 019, finding 3
        path = Path(root) / "config.json"
        path.write_text(json.dumps({**json.loads(json.dumps(Config().__dict__)), **fields}))
        return path

    def test_default_and_bounds(self):
        self.assertEqual(Config.load(self.save()).auto_fix_rounds, 2)
        for value in (0, 3, 5):
            self.assertEqual(Config.load(self.save(auto_fix_rounds=value)).auto_fix_rounds, value)
        for value in (-1, 6, "2"):
            with self.assertRaises(ValueError, msg=str(value)):
                Config.load(self.save(auto_fix_rounds=value))


class AutoFixRoundsConfigCleanupTests(unittest.TestCase):
    """019 Finding 3: AutoFixRoundsConfigTests must not leave its mkdtemp
    scratch directories behind (every FolderTestCase class here cleans up)."""

    def test_save_scratch_dirs_are_removed(self):
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def tracked_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created.append(path)
            return path

        suite = unittest.TestSuite([AutoFixRoundsConfigTests("test_default_and_bounds")])
        result = unittest.TestResult()
        with mock.patch.object(tempfile, "mkdtemp", tracked_mkdtemp):
            suite.run(result)
        self.assertEqual((result.testsRun, len(result.errors) + len(result.failures)), (1, 0))
        self.assertTrue(created, "the test under check uses tempfile.mkdtemp")
        self.assertEqual([path for path in created if Path(path).exists()], [],
                         "every scratch directory must be removed when the test ends")


if __name__ == "__main__":
    unittest.main()
