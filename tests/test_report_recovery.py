"""Recovery Task 1: strict role reports and exactly one bounded read-only repair.

Deterministic coverage that needs no nested sandbox: the typed validation
errors, the repair budget and every guard around it (absent/unsafe session,
stop, expired deadline, quota/setup, transport loss, controller restart), the
recorded read-only repair boundary, and the durable marker's survival across
resume and the workflow/fix-loop collection paths. The real-launch boundary
tests with the fake Pi and jcode runtimes live in test_integrated_worker.py
and test_jcode_integrations.py and need the outer host (OUTER-HOST-ONLY:).
"""
import io
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.contract import (RoleReportError, load_report_template, validate_intermediate,
                                    validate_role_report)
from agent_harness.providers import ProviderError
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_integrations import integration_fixture
from test_worker import FolderTestCase, git

#: The sentence the repair prompt always carries, so a worker (or a fake
#: runtime) can tell the one report-format repair from new implementation
#: instructions.
REPAIR_PROMPT_MARKER = "could not read your final report"


def report_text(**changes):
    """A valid version-2 implement report as the call's response.txt keeps it."""
    report = {"report_version": "2", "role": "implement", "summary": "did the work",
              "complete": True, "status": "done", "questions": [], "risks": "none",
              "checks": [{"command": "echo ok", "passed": True, "evidence": "ok"}]}
    report.update(changes)
    return json.dumps(report)


def malformed_text():
    """A report a model might wrap in prose: present, but not bare JSON."""
    return "Here is my final report:\n```json\n" + report_text() + "\n```\nThanks!"


def pi_events(text=None, error=None):
    """Pi's final JSON event for one run: an assistant answer or an error."""
    message = {"role": "assistant", "provider": "zai", "model": "glm-5.3",
               "stopReason": "error" if error else "stop"}
    if error:
        message["errorMessage"] = error
    else:
        message["content"] = [{"type": "text", "text": text}]
    return json.dumps({"type": "agent_end", "willRetry": False, "messages": [message]}) + "\n"


class DeadProcess:
    """The detached runner under the patched Popen: dead on arrival."""

    pid = 999999
    returncode = 0

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


class AnswerProcess:
    """One scripted Pi run: its stdout is the final event; stdin absorbs the
    prompt the controller writes."""

    returncode = 0

    def __init__(self, text):
        self.pid = 4242
        self.stdout = io.StringIO(text)
        self.stdin = io.StringIO()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ScriptedPi:
    """subprocess.Popen stand-in for the worker's own launches only: runner
    launches die at once, worker launches answer from a script (one entry per
    launch) and keep a session file the way the real CLI does — appended in
    --session-dir, continued via --session. Everything else (git, pgrep, ...)
    goes to the real Popen."""

    def __init__(self, runs=()):
        self.runs, self.launches = list(runs), []
        self.real = worker_module.subprocess.Popen

    def scripted_launch(self, cmd):
        return cmd[0] == sys.executable or cmd[0] == worker_module.SANDBOX_EXEC

    def __call__(self, cmd, **kwargs):
        if not self.scripted_launch(cmd):
            return self.real(cmd, **kwargs)
        if cmd[0] == sys.executable:  # the detached runner
            return DeadProcess()
        run = self.runs.pop(0) if self.runs else {}
        self.launches.append(list(cmd))
        session = None
        if "--session-dir" in cmd:
            session = Path(cmd[cmd.index("--session-dir") + 1]) / "conversation.jsonl"
        elif "--session" in cmd:
            session = Path(cmd[cmd.index("--session") + 1])
        if run.get("keep_session", True) and "--session-dir" in cmd:
            session.parent.mkdir(parents=True, exist_ok=True)
            with session.open("a") as log:
                log.write(json.dumps({"role": "user"}) + "\n")
        if run.get("memory_ready") and kwargs.get("stderr") is not None:
            kwargs["stderr"].write("AGENT_MANAGER_MEMORY_READY\n")
            kwargs["stderr"].flush()
        return AnswerProcess(pi_events(run.get("text"), run.get("error")))


class StrictReportValidationTests(unittest.TestCase):
    """Only report decoding/schema/consistency failures become RoleReportError."""

    def test_prose_around_json_is_a_role_report_error(self):
        with self.assertRaises(RoleReportError) as caught:
            validate_role_report(malformed_text(), "implement")
        self.assertIsInstance(caught.exception.__cause__, ValueError)

    def test_invalid_json_comma_is_a_role_report_error(self):
        with self.assertRaises(RoleReportError) as caught:
            validate_role_report(report_text()[:-1] + ",}", "implement")
        self.assertIsInstance(caught.exception.__cause__, ValueError)

    def test_missing_checks_passed_is_a_role_report_error(self):
        broken = json.loads(report_text())
        del broken["checks"][0]["passed"]
        with self.assertRaises(RoleReportError):
            validate_role_report(json.dumps(broken), "implement")

    def test_wrong_role_is_a_role_report_error(self):
        with self.assertRaises(RoleReportError):
            validate_role_report(report_text(role="task_review"), "implement")

    def test_contradictory_complete_and_status_is_a_role_report_error(self):
        with self.assertRaises(RoleReportError):
            validate_role_report(report_text(complete=False), "implement")

    def test_role_report_error_is_a_valueerror(self):
        self.assertTrue(issubclass(RoleReportError, ValueError))
        # Other provider/setup errors keep their own classification.
        self.assertNotIsInstance(ProviderError("x"), RoleReportError)

    def test_valid_reports_stay_valid(self):
        report = validate_role_report(report_text(), "implement")
        self.assertTrue(report["complete"])
        context = validate_role_report(
            report_text(complete=False, status="needs_context", questions=["Which greeting?"],
                        summary="blocked"), "implement")
        self.assertEqual(context["status"], "needs_context")


class IntermediateFieldTests(unittest.TestCase):
    """Item 3 (NEXT_UPDATE_PLAN): the version-2 role report gains an optional
    `intermediate` array — every file a call left in the repository that is
    not a deliverable, each with a one-line purpose, so `cleanup` removes
    exactly what the calls declared. Recorded reports (and every existing
    fixture) stay valid without the field; the entries are strict."""

    @staticmethod
    def entry(**changes):
        return {**{"path": "scratch/build.log", "purpose": "compiler log kept for debugging"}, **changes}

    def test_a_report_with_intermediate_validates(self):
        report = validate_role_report(report_text(intermediate=[self.entry()]), "implement")
        self.assertEqual(report["intermediate"][0]["path"], "scratch/build.log")

    def test_a_report_without_the_field_still_validates(self):
        self.assertNotIn("intermediate", validate_role_report(report_text(), "implement"))

    def test_bad_entries_are_refused(self):
        for name, entry in (("absolute path", self.entry(path="/tmp/build.log")),
                            ("parent traversal", self.entry(path="../outside.txt")),
                            ("traversal inside", self.entry(path="sub/../../outside.txt")),
                            ("empty path", self.entry(path="")),
                            ("blank purpose", self.entry(purpose=" ")),
                            ("extra key", {**self.entry(), "size": 12})):
            with self.subTest(name=name):
                with self.assertRaises(RoleReportError):
                    validate_role_report(report_text(intermediate=[entry]), "implement")

    def test_intermediate_must_be_an_array_of_path_purpose_objects(self):
        for value in ("scratch/build.log", 3, ["scratch/build.log"],
                      [{"path": "a"}], [{"purpose": "p"}]):
            with self.subTest(value=value):
                with self.assertRaises(RoleReportError):
                    validate_role_report(report_text(intermediate=value), "implement")

    def test_the_report_template_carries_a_valid_intermediate_example(self):
        template = load_report_template()
        self.assertTrue(template["intermediate"], "the template must show one example entry")
        validate_intermediate(template["intermediate"])  # the example is a valid one


class RepairTestCase(FolderTestCase):
    """A repository with integrated (superpowers, version 2) worker calls whose
    Pi launches are scripted: every repair behaviour is driven in-process."""

    def setUp(self):
        super().setUp()
        fixture_root = self.root / "integration"
        self.cfg, self.repo, self.memory, _ = integration_fixture(fixture_root)
        git(self.repo, "init", "-q")
        self.home = self.root / "home"
        self.home.mkdir()
        pi = self.home / "pi"
        pi.write_text("#!/bin/sh\n")
        pi.chmod(0o700)
        self.cfg.pi_bin = str(pi)
        self.cfg.scratch_dir = str(self.root / "scratch")
        self.cfg.worker_resume_delays = []
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.stage = {"title": "greeting", "task": "write greeting", "acceptance": "greeting exists",
                      "skills": ["ecc:error-handling"], "role": "implement"}
        self.pi = ScriptedPi()

    def tearDown(self):
        self.store.db.close()
        super().tearDown()

    def scripted(self, *runs):
        self.pi = ScriptedPi(runs)
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=self.pi)
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.pi

    def start_call(self, **options):
        settings = {"folder": self.repo, "stage": self.stage, "tools": ["read", "write", "bash"],
                    "grants": [self.memory]}
        settings.update(options)
        result = self.workers.start(**settings)
        self.assertEqual(result["status"], "started", result)
        return result["call_id"]

    def run_call(self, call_id):
        """Drive the call's runner body in-process and return its final status."""
        self.workers.run(call_id)
        return self.workers.status(call_id)

    @staticmethod
    def flag(command, name):
        return command[command.index(name) + 1] if name in command else None


class RepairLifecycleTests(RepairTestCase):
    def test_malformed_then_valid_uses_exactly_one_repair(self):
        self.scripted({"text": malformed_text()}, {"text": report_text()})
        call_id = self.start_call()
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertEqual(len(self.pi.launches), 2)
        call_dir = self.workers.calls / call_id
        self.assertIn("Here is my final report", (call_dir / "report-attempt-0.txt").read_text())
        self.assertEqual((call_dir / "report-attempt-1.txt").read_text(), report_text())
        self.assertEqual((call_dir / "response.txt").read_text(), report_text())
        repair = status["report_repair"]
        self.assertTrue(repair["attempted"])
        self.assertTrue(repair["succeeded"])
        self.assertTrue(repair["validation_error"])
        self.assertTrue(Path(repair["session"]).is_file())
        self.assertEqual(repair["before_tree"], repair["after_tree"])
        # The original launch evidence survives: argv, prompt and profile.
        self.assertEqual(self.flag(status["command"], "--tools"), "read,write,bash,remember,recall,mcp")
        self.assertEqual(self.flag(status["repair_command"], "--tools"), "read,remember,recall")
        self.assertEqual(self.flag(status["repair_command"], "--session"), repair["session"])
        self.assertNotIn("--session-dir", status["repair_command"])
        prompt = (call_dir / "report-repair-prompt.txt").read_text()
        self.assertIn(REPAIR_PROMPT_MARKER, prompt)
        self.assertIn("report-format repair only", prompt)
        self.assertIn('"report_version"', prompt)
        self.assertNotIn("continue the stage", prompt)
        self.assertIn("write greeting", (call_dir / "prompt.txt").read_text())
        # A valid repaired done report flows through the ordinary controller
        # checks: the stage-gate sees the same literal complete=true.
        self.assertTrue(WorkerCalls.has_stage_checks(
            {"stage": {"title": "t", "task": "t", "acceptance": "a", "checks": ["true"]}},
            status["report"]))
        original_profile = (call_dir / "sandbox.sb").read_text()
        repair_profile = (call_dir / "report-repair.sb").read_text()
        self.assertIn(f'(subpath "{self.repo}")', original_profile)
        self.assertNotIn(f'(subpath "{self.repo}")', repair_profile)
        self.assertIn(f'(subpath "{self.memory}")', repair_profile)
        self.assertIn(f'(subpath "{self.workers.scratch(call_id)}")', repair_profile)
        for profile in (original_profile, repair_profile):
            self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', profile)

    def test_second_malformed_report_fails_after_one_repair(self):
        self.scripted({"text": malformed_text()}, {"text": malformed_text()})
        call_id = self.start_call()
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "error")
        self.assertIn("report repair failed", status["failure"]["message"])
        self.assertIn("still invalid", status["failure"]["message"])
        self.assertEqual(len(self.pi.launches), 2)
        repair = status["report_repair"]
        self.assertTrue(repair["attempted"])
        self.assertFalse(repair["succeeded"])
        self.assertIsNotNone(repair["after_tree"])
        self.assertFalse((self.workers.calls / call_id / "response.txt").exists())

    def test_absent_session_refuses_repair(self):
        self.scripted({"text": malformed_text(), "keep_session": False})
        status = self.run_call(self.start_call())
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "error")
        self.assertIn("kept no conversation", status["failure"]["message"])
        self.assertEqual(len(self.pi.launches), 1)
        self.assertNotIn("report_repair", status)

    def test_unsafe_session_refuses_repair(self):
        self.scripted({"text": malformed_text()})
        call_id = self.start_call()
        with mock.patch.object(self.workers, "session_file",
                               side_effect=ValueError("Unsafe jcode session id: '../x'")):
            status = self.run_call(call_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "error")
        self.assertIn("unusable", status["failure"]["message"])
        self.assertEqual(len(self.pi.launches), 1)
        self.assertNotIn("report_repair", status)

    def test_stop_request_prevents_the_repair(self):
        self.scripted()  # no launch may happen at all
        call_id = self.start_call()
        _, spec, _ = self.workers.read(call_id)
        call_dir = self.workers.calls / call_id
        stopped = threading.Event()
        stopped.set()
        with self.assertRaisesRegex(ProviderError, "Stopped by the manager"):
            self.workers.repair_report(spec, call_dir, stopped,
                                       time.monotonic() + 3600, RoleReportError("bad report"))
        self.assertEqual(self.pi.launches, [])
        self.assertNotIn("report_repair", json.loads((call_dir / "status.json").read_text()))

    def test_expired_deadline_prevents_the_repair(self):
        self.scripted()  # no launch may happen at all
        call_id = self.start_call()
        _, spec, _ = self.workers.read(call_id)
        call_dir = self.workers.calls / call_id
        with self.assertRaisesRegex(RoleReportError, "deadline"):
            self.workers.repair_report(spec, call_dir, threading.Event(),
                                       time.monotonic() - 1, RoleReportError("bad report"))
        self.assertEqual(self.pi.launches, [])
        self.assertNotIn("report_repair", json.loads((call_dir / "status.json").read_text()))

    def test_quota_during_repair_keeps_quota_distinct(self):
        self.scripted({"text": malformed_text()}, {"error": "rate limit exceeded"})
        status = self.run_call(self.start_call())
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "exhausted")
        self.assertEqual(len(self.pi.launches), 2)
        repair = status["report_repair"]
        self.assertTrue(repair["attempted"])
        self.assertFalse(repair["succeeded"])
        self.assertEqual(repair["before_tree"], repair["after_tree"])

    def test_transport_failure_during_repair_gets_no_new_retry_budget(self):
        self.scripted({"text": malformed_text()}, {"error": "Connection error."})
        status = self.run_call(self.start_call())
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "transient")
        self.assertEqual(len(self.pi.launches), 2)  # the original and the repair: no third launch
        self.assertTrue(status["report_repair"]["attempted"])

    def test_memory_root_overlapping_the_source_refuses_repair(self):
        self.scripted({"text": malformed_text()})
        call_id = self.start_call()
        spec_path = self.workers.calls / call_id / "call.json"
        spec = json.loads(spec_path.read_text())
        spec["integrations"]["memory_dir"] = str(self.repo / "memory-inside")
        spec_path.write_text(json.dumps(spec, indent=2) + "\n")
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "error")
        self.assertIn("overlaps", status["failure"]["message"])
        self.assertEqual(len(self.pi.launches), 1)
        self.assertNotIn("report_repair", status)

    def test_repair_budget_survives_a_controller_restart(self):
        self.scripted({"text": malformed_text()}, {"text": malformed_text()})
        call_id = self.start_call()
        self.run_call(call_id)
        # A fresh controller over the same runtime: the marker is durable state.
        restarted = WorkerCalls(self.cfg, self.store, self.home)
        status = restarted.status(call_id)
        self.assertTrue(status["report_repair"]["attempted"])
        self.assertFalse(status["report_repair"]["succeeded"])
        self.assertTrue(json.loads((self.workers.calls / call_id / "status.json").read_text())
                        ["report_repair"]["attempted"])
        with self.assertRaisesRegex(ValueError, "one report repair"):
            restarted.resume(call_id, "Please continue")
        # No new implementation dispatch happened: the one original call exists.
        self.assertEqual(sorted(path.parent.name for path in self.workers.calls.glob("*/call.json")),
                         [call_id])

    def test_exhausted_repair_cannot_be_repaired_again_by_the_same_call(self):
        self.scripted({"text": malformed_text()}, {"text": malformed_text()},
                      {"text": malformed_text()})
        call_id = self.start_call()
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "failed")
        with self.assertRaisesRegex(RoleReportError, "already attempted"):
            self.workers.execute(json.loads((self.workers.calls / call_id / "call.json").read_text()),
                                 self.workers.calls / call_id, threading.Event())
        self.assertEqual(len(self.pi.launches), 3)  # both failed launches plus one repeat, no repair

    def test_restart_before_the_marker_keeps_ordinary_lost_call_semantics(self):
        # A controller loss during the original attempt (before any marker was
        # written) is an ordinary lost call: the conversation may be resumed as
        # usual and the repair budget is still untouched.
        from agent_harness.folder import Folder
        self.scripted()  # the runner is dead on arrival: the call never ran
        call_id = self.start_call()
        call_dir = self.workers.calls / call_id
        spec = json.loads((call_dir / "call.json").read_text())
        session = self.workers.session_dir(call_id) / "conversation.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text("{}\n")
        status = self.workers.finish(call_dir, spec, Folder(spec["folder"]), None,
                                     {"kind": "lost", "reset_at": None,
                                      "message": "The worker runner exited without recording a result"},
                                     state="lost")
        self.assertEqual(status["state"], "lost")
        self.assertNotIn("report_repair", status)
        resumed = self.workers.resume(call_id, "Continue where you stopped")
        self.assertEqual(resumed["status"], "started", resumed)
        self.assertNotIn("report_repair",
                         json.loads((self.workers.calls / resumed["call_id"] / "status.json").read_text()))

    def test_successful_repair_marker_blocks_a_second_repair_after_resume(self):
        self.scripted({"text": malformed_text()}, {"text": report_text()})
        call_id = self.start_call()
        self.assertEqual(self.run_call(call_id)["state"], "finished")
        resumed = self.workers.resume(call_id, "Extend the greeting")
        self.assertEqual(resumed["status"], "started", resumed)
        resumed_status = json.loads((self.workers.calls / resumed["call_id"] / "status.json").read_text())
        self.assertTrue(resumed_status["report_repair"]["attempted"])  # inherited, budget not reset
        self.scripted({"text": malformed_text()})
        status = self.run_call(resumed["call_id"])
        self.assertEqual(status["state"], "failed")
        self.assertIn("already attempted", status["failure"]["message"])
        self.assertEqual(len(self.pi.launches), 1)  # no repair for the continued conversation

    def test_setup_error_during_repair_keeps_setup_distinct(self):
        from agent_harness.integrations import IntegrationError
        self.scripted({"text": malformed_text()}, {"text": report_text()})
        call_id = self.start_call()
        real, seen = self.workers.integrations.verify, {"n": 0}

        def flaky(manifest):
            seen["n"] += 1
            if seen["n"] >= 2:  # the original attempt verified fine; the repair's launch does not
                raise IntegrationError("Pinned integration source changed")
            return real(manifest)

        with mock.patch.object(self.workers.integrations, "verify", side_effect=flaky):
            status = self.run_call(call_id)
        self.assertEqual(seen["n"], 2)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "setup")
        self.assertIn("Pinned integration source changed", status["failure"]["message"])
        self.assertEqual(len(self.pi.launches), 1)  # no new implementation launch
        self.assertTrue(status["report_repair"]["attempted"])  # durable before the launch

    def test_repaired_needs_context_report_keeps_its_hold_semantics(self):
        self.scripted({"text": malformed_text()},
                      {"text": report_text(complete=False, status="needs_context",
                                           questions=["Which spec section?"], summary="blocked")})
        status = self.run_call(self.start_call())
        self.assertEqual(status["state"], "finished")
        self.assertFalse(status["complete"])
        self.assertTrue(status["report_repair"]["succeeded"])
        self.assertEqual(len(self.pi.launches), 2)

    def test_valid_needs_context_report_is_never_sent_to_repair(self):
        self.scripted({"text": report_text(complete=False, status="needs_context",
                                           questions=["Which greeting?"], summary="blocked")})
        status = self.run_call(self.start_call())
        self.assertEqual(status["state"], "finished")
        self.assertFalse(status["complete"])
        self.assertEqual(len(self.pi.launches), 1)
        self.assertNotIn("report_repair", status)

    def test_version_one_integrated_calls_keep_the_strict_failure(self):
        self.scripted({"text": malformed_text(), "memory_ready": True})
        call_id = self.start_call()
        spec_path = self.workers.calls / call_id / "call.json"
        spec = json.loads(spec_path.read_text())
        spec["integrations"]["version"] = 1
        spec_path.write_text(json.dumps(spec, indent=2) + "\n")
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "error")
        self.assertEqual(len(self.pi.launches), 1)
        self.assertNotIn("report_repair", status)

    def test_legacy_calls_are_unchanged_by_the_repair_machinery(self):
        self.scripted({"text": json.dumps({"summary": "done", "complete": True, "risks": "",
                                           "checks": [{"command": "true", "passed": True,
                                                       "evidence": "ok"}]})})
        stage = {"title": "greeting", "task": "write greeting", "acceptance": "greeting exists"}
        status = self.run_call(self.start_call(stage=stage, mode="legacy", grants=[]))
        self.assertEqual(status["state"], "finished")
        self.assertEqual(len(self.pi.launches), 1)
        self.assertNotIn("report_repair", status)


if __name__ == "__main__":
    unittest.main()
