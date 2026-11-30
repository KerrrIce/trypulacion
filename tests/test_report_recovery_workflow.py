"""Recovery Task 4: the whole headless workflow delivers a two-stage objective
through real report recovery.

Two layers, the split the recovery tasks established (see test_report_recovery.py):

* ``WorkflowRecoveryWiringTests`` runs everywhere: the real ``Engine``,
  ``WorkerCalls`` and ``SuperpowersWorkflow`` drive the real report-repair
  code in-process (marker, snapshots, reduced argv, profiles), with only the
  Pi *process* scripted the way test_report_recovery.py scripts it. It proves
  the workflow wiring around repair: a repaired implementer report and a
  repaired reviewer report still deliver both stages with fresh independent
  reviews, an unrepaired second malformed report holds the job for the
  manager, and a valid needs_context report holds without an invented answer.
* ``ReportRecoveryWorkflowTests`` needs the outer host: real detached worker
  processes launched through Seatbelt against a scripted fake Pi executable,
  on the temporary duration project below. Parser first, formatter second,
  controller-run checks, an integration round-trip check and fresh cumulative
  review — with one malformed implementer report and, separately, one
  malformed reviewer report repaired through the real path. Negative
  fixtures keep their expected failures as observations: the formatter stub
  fails the whole-objective integration check and blocks completion, failing
  checks and blocking findings use the existing bounded code-fix path, and an
  interrupted repair survives a controller restart without a second repair or
  a new implementation dispatch. These skip in-worker with OUTER-HOST-ONLY:
  (AM-010) and the manager runs them on the outer host.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import worker as worker_module
from agent_harness.contract import PLAN_V2_SCHEMA
from agent_harness.engine import Engine
from agent_harness.folder import Folder, FolderBusy
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_harness import FakeProviders, git, isolated_host_configs
from test_integrations import integration_fixture
from test_report_recovery import (AnswerProcess, DeadProcess, ScriptedPi,
                                  REPAIR_PROMPT_MARKER, pi_events)

#: The fixed clock the fake managers and the engine share.
NOW = 1_900_000_000

# -- the temporary project: a duration helper in two stages ------------------
#
# Stage one implements parse_duration (format_duration stays the factory
# stub); stage two implements format_duration. The controller-run checks are
# the stage's own unit tests plus, in stage two, the whole-objective
# integration round trip parse_duration(format_duration(n)) == n — the exact
# shape whose partial-delivery failure the frozen benchmark fixtures showed.

PROJECT_STUBS = (
    'def parse_duration(text):\n'
    '    raise NotImplementedError("parse_duration arrives in stage one")\n'
    '\n'
    '\n'
    'def format_duration(seconds):\n'
    '    raise NotImplementedError("format_duration arrives in stage two")\n'
)

PARSE_BODY = (
    'def parse_duration(text):\n'
    '    if not isinstance(text, str):\n'
    '        raise TypeError("duration must be a string")\n'
    '    parts = text.split()\n'
    '    if not parts:\n'
    '        raise ValueError(f"invalid duration {text!r}")\n'
    '    total = 0\n'
    '    for part in parts:\n'
    '        number, unit = part[:-1], part[-1:]\n'
    '        if not number.isdigit() or unit not in ("h", "m", "s") or int(number) > 1000000:\n'
    '            raise ValueError(f"invalid duration {text!r}")\n'
    '        total += int(number) * {"h": 3600, "m": 60, "s": 1}[unit]\n'
    '    if total <= 0:\n'
    '        raise ValueError(f"invalid duration {text!r}")\n'
    '    return total\n'
)

FORMAT_BODY = (
    'def format_duration(seconds):\n'
    '    if isinstance(seconds, bool) or not isinstance(seconds, int):\n'
    '        raise TypeError("seconds must be an integer")\n'
    '    if seconds <= 0:\n'
    '        raise ValueError("seconds must be positive")\n'
    '    hours, rest = divmod(seconds, 3600)\n'
    '    minutes, moment = divmod(rest, 60)\n'
    '    parts = [f"{hours}h" if hours else "", f"{minutes}m" if minutes else "",\n'
    '             f"{moment}s" if moment else ""]\n'
    '    return " ".join(part for part in parts if part)\n'
)

PARSE_ONLY_PROJECT = (
    PARSE_BODY
    + '\n\n\n'
    + 'def format_duration(seconds):\n'
    + '    raise NotImplementedError("format_duration arrives in stage two")\n'
)
FULL_PROJECT = PARSE_BODY + "\n\n\n" + FORMAT_BODY

TEST_PARSE = (
    'import unittest\n'
    'from duration import parse_duration\n'
    '\n'
    '\n'
    'class ParseDurationTests(unittest.TestCase):\n'
    '    def test_examples(self):\n'
    "        self.assertEqual(parse_duration('1h 30m'), 5400)\n"
    "        self.assertEqual(parse_duration('45s'), 45)\n"
    "        self.assertEqual(parse_duration('2h'), 7200)\n"
    "        self.assertEqual(parse_duration('1h 5m 3s'), 3903)\n"
    "        self.assertEqual(parse_duration('90m'), 5400)\n"
    '\n'
    '    def test_invalid(self):\n'
    "        for bad in ('', 'abc', '1x', '0s'):\n"
    '            with self.assertRaises(ValueError):\n'
    '                parse_duration(bad)\n'
    '\n'
    '    def test_type(self):\n'
    '        with self.assertRaises(TypeError):\n'
    '            parse_duration(90)\n'
)

TEST_FORMAT = (
    'import unittest\n'
    'from duration import format_duration\n'
    '\n'
    '\n'
    'class FormatDurationTests(unittest.TestCase):\n'
    '    def test_examples(self):\n'
    "        self.assertEqual(format_duration(5400), '1h 30m')\n"
    "        self.assertEqual(format_duration(45), '45s')\n"
    "        self.assertEqual(format_duration(7200), '2h')\n"
    "        self.assertEqual(format_duration(3605), '1h 5s')\n"
    '\n'
    '    def test_invalid(self):\n'
    '        with self.assertRaises(ValueError):\n'
    '            format_duration(0)\n'
    '\n'
    '    def test_type(self):\n'
    '        with self.assertRaises(TypeError):\n'
    "            format_duration('45')\n"
)

# The check commands keep the tree byte-stable while they run (no __pycache__),
# so the batch's before/after provenance snapshots stay comparable.
CHECK_PARSE = "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_parse_duration.py'"
CHECK_FORMAT = "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_format_duration.py'"
CHECK_ROUNDTRIP = ('PYTHONDONTWRITEBYTECODE=1 python3 -c "from duration import parse_duration, '
                   'format_duration; assert all(parse_duration(format_duration(n)) == n '
                   'for n in range(1, 3000))"')

TOOLS = ["read", "edit", "write", "bash"]


def plan_stages():
    """The approved two-stage plan the fake manager allocates."""
    first = {"title": "Implement parse_duration",
             "task": "Implement parse_duration in duration.py per the approved specification, "
                     "replacing its stub, and add tests/test_parse_duration.py.",
             "acceptance": "parse_duration passes its unit tests",
             "role": "implement", "skills": ["ecc:error-handling"],
             "worker_tools": list(TOOLS), "required_tools": [], "worker_cwd": "",
             "worker_runtime": "pi", "checks": [CHECK_PARSE]}
    second = {"title": "Implement format_duration",
              "task": "Implement format_duration in duration.py per the approved specification, "
                      "replacing its stub, and add tests/test_format_duration.py.",
              "acceptance": "format_duration passes its unit tests and the duration round trip holds",
              "role": "implement", "skills": ["ecc:error-handling"],
              "worker_tools": list(TOOLS), "required_tools": [], "worker_cwd": "",
              "worker_runtime": "pi",
              "checks": [CHECK_PARSE, CHECK_FORMAT, CHECK_ROUNDTRIP]}
    return [first, second]


def implement_report(**changes):
    report = {"report_version": "2", "role": "implement", "summary": "implemented the stage",
              "complete": True, "status": "done", "questions": [], "risks": "",
              "checks": [{"command": "python3 -m unittest discover -s tests", "passed": True,
                          "evidence": "ok"}]}
    report.update(changes)
    return report


def review_report(package, role, spec="pass", quality="pass", findings=()):
    return {"report_version": "2", "role": role, "summary": "reviewed the evidence package",
            "complete": True, "status": "done", "questions": [], "risks": "",
            "checks": [{"command": "read the evidence package", "passed": True,
                        "evidence": "base and head copied from the package"}],
            "spec_verdict": spec, "quality_verdict": quality, "findings": list(findings),
            "reviewed_base": (package or {}).get("base"), "reviewed_head": (package or {}).get("head")}


def wrapped(text):
    """A report a model might wrap in prose: present, but not bare JSON."""
    return "My final report follows.\n```json\n" + text + "\n```\nThanks!"


class Managers(FakeProviders):
    """The fake supervisor: allocate the two-stage plan, approve every review."""

    def __init__(self, now, stages):
        super().__init__(now)
        self.stages = stages

    def invoke(self, provider, role, effort, prompt, cwd, schema=None, **kwargs):
        if schema is PLAN_V2_SCHEMA:
            self.calls.append({"role": role, "schema": schema, "prompt": prompt})
            return json.dumps({"stages": self.stages, "permission_requests": [],
                               "needs_input": False, "questions": []})
        answer = json.loads(super().invoke(provider, role, effort, prompt, cwd, schema, **kwargs))
        answer["skills"] = ["ecc:error-handling"]
        return json.dumps(answer)


def flag(command, name):
    return command[command.index(name) + 1] if name in command else None


# -- the shared fixture -------------------------------------------------------


class WorkflowFixture(unittest.TestCase):
    """A temporary duration project, a fake-manager engine and real worker
    calls over one runtime. Subclasses decide how the worker process runs."""

    HELD = ("completed", "cancelled", "adopted", "paused_error", "paused_review", "paused_config",
            "paused_manual", "paused_tools", "paused_input", "paused_approval")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        git(self.repo, "init", "-q")
        (self.repo / "duration.py").write_text(PROJECT_STUBS)
        (self.repo / "tests").mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.fake_pi = self.root / "pi"
        self.fake_pi.write_text("#!/bin/sh\n")
        self.fake_pi.chmod(0o700)
        self.cfg.pi_bin = str(self.fake_pi)
        self.cfg.scratch_dir = str(self.root / "scratch")
        self.cfg.worker_resume_delays = []
        self.cfg.standing_grants["paths"] = [str(self.memory)]
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.providers = Managers(lambda: NOW, plan_stages())
        self.engines = [self.make_engine(self.providers)]
        self.spec = self.root / "approved-spec.md"
        self.spec.write_text("Duration helper: parse_duration in stage one, format_duration in "
                             "stage two, each with unit tests; the round trip must hold.\n")
        isolated_host_configs(self, self.root)

    def make_engine(self, providers=None):
        engine = Engine(self.cfg, self.store, providers or Managers(lambda: NOW, plan_stages()),
                        WorkerCalls(self.cfg, self.store, self.home), lambda: NOW)
        return engine

    @property
    def engine(self):
        return self.engines[0]

    def tearDown(self):
        for engine in self.engines:
            if engine.timer:
                engine.timer.cancel()
        self.store.db.close()
        self.temp.cleanup()

    def run_pending_call(self, job_id):
        raise NotImplementedError

    def settle(self, job, rounds=200):
        """Wake the engine until the job settles in a held state."""
        for _ in range(rounds):
            self.run_pending_call(job["id"])
            self.engine.wake()
            current = self.store.get(job["id"])
            if current["status"] in self.HELD:
                return current
        self.fail("The workflow did not settle")

    def call_specs(self, role=None):
        """Every call's spec, oldest first (call ids are random UUIDs)."""
        specs = []
        for path in self.workers.calls.glob("*/call.json"):
            spec = json.loads(path.read_text())
            if role is None or spec.get("stage", {}).get("role", "implement") == role:
                specs.append(spec)
        return sorted(specs, key=lambda spec: spec["created_at"])

    def implementation_titles(self):
        titles = {}
        for spec in self.call_specs():
            stage = spec.get("stage", {})
            if stage.get("role", "implement") == "implement":
                titles[stage["title"]] = titles.get(stage["title"], 0) + 1
        return titles

    def call_status(self, spec):
        return json.loads((self.workers.calls / spec["call_id"] / "status.json").read_text())

    def finished_implement_calls(self, title):
        found = []
        for spec in self.call_specs("implement"):
            if spec["stage"]["title"] == title:
                found.append((spec, self.call_status(spec)))
        return found

    def packages(self, job):
        """The job's review packages, oldest first."""
        directory = self.store.root / "review-packages" / job["id"]
        found = [(path, json.loads(path.read_text())) for path in directory.glob("*.json")]
        return [package for _, package in sorted(found, key=lambda pair: pair[0].stat().st_mtime)]

    def package_titled(self, job, title):
        for package in self.packages(job):
            if package["task"]["title"] == title:
                return package
        self.fail(f"No review package titled {title!r}")

    def assert_duration_functions(self, formatter=True):
        namespace = {}
        exec((self.repo / "duration.py").read_text(), namespace)
        self.assertEqual(namespace["parse_duration"]("1h 30m"), 5400)
        if formatter:
            self.assertEqual(namespace["format_duration"](3605), "1h 5s")
        else:
            with self.assertRaises(NotImplementedError):
                namespace["format_duration"](45)


# -- the in-sandbox workflow wiring (runs everywhere) -------------------------


class RolePi(ScriptedPi):
    """ScriptedPi keyed by worker role: each role pops behaviours from its own
    queue, so the original launch can be malformed while its repair (the next
    launch of the same role) is clean. Review reports echo the newest review
    package's base and head — exactly what a real reviewer copies from its
    evidence package."""

    def __init__(self, behaviors, packages_dir):
        super().__init__()
        self.behaviors, self.packages_dir = behaviors, packages_dir
        self.seen = []

    def newest_package(self):
        packages = sorted(self.packages_dir.glob("*/*.json"), key=lambda path: path.stat().st_mtime)
        return json.loads(packages[-1].read_text()) if packages else {}

    def __call__(self, cmd, **kwargs):
        if not self.scripted_launch(cmd):
            return self.real(cmd, **kwargs)
        if cmd[0] == sys.executable:  # the detached runner: dead on arrival
            return DeadProcess()
        role = (kwargs.get("env") or {}).get("AGENT_MANAGER_ROLE", "implement")
        queue = self.behaviors.get(role) or []
        malformed, overrides = queue.pop(0) if queue else (False, {})
        if role in ("task_review", "final_review"):
            report = review_report(self.newest_package(), role, **overrides)
        else:
            report = implement_report(**overrides)
        self.seen.append((role, malformed, report["status"]))
        self.launches.append(list(cmd))
        if "--session-dir" in cmd:  # keep the conversation the way the CLI does
            session = Path(cmd[cmd.index("--session-dir") + 1]) / "conversation.jsonl"
            session.parent.mkdir(parents=True, exist_ok=True)
            with session.open("a") as log:
                log.write(json.dumps({"role": "user"}) + "\n")
        text = wrapped(json.dumps(report)) if malformed else json.dumps(report)
        return AnswerProcess(pi_events(text))


class WorkflowRecoveryWiringTests(WorkflowFixture):
    """The workflow wiring around the real repair code, in-process."""

    def setUp(self):
        super().setUp()
        # Controller-run checks need a real Seatbelt launch (run_checks runs
        # the commands under the call's profile), so the in-sandbox wiring
        # class plans check-free stages: [] is the schema's explicit "no
        # command can check the stage". Every check assertion lives in the
        # host-only class below.
        self.engine.providers.stages = [{**stage, "checks": []} for stage in plan_stages()]
        self.ran = set()
        self.pi = RolePi({}, self.store.root / "review-packages")
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=self.pi)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_pending_call(self, job_id):
        call = self.store.get(job_id).get("worker_call")
        if call and call not in self.ran:
            self.ran.add(call)
            self.workers.run(call)  # the runner body, in-process

    def test_repaired_reports_deliver_both_stages_with_fresh_reviews(self):
        # One malformed implementer report (stage one) and one malformed
        # reviewer report (stage one's task review), both repaired through the
        # real path: the job still completes with both stages accepted.
        self.pi.behaviors = {"implement": [(True, {})], "task_review": [(True, {})]}
        job = self.engine.add("duration helper", self.repo, spec=self.spec)
        result = self.settle(job)
        self.assertEqual(result["status"], "completed", result.get("pause_reason"))
        # Launches: stage-one implementer (malformed, repair), its reviewer
        # (malformed, repair), stage-two implementer, its reviewer, the final
        # cumulative reviewer.
        self.assertEqual([role for role, _, _ in self.pi.seen],
                         ["implement", "implement", "task_review", "task_review",
                          "implement", "task_review", "final_review"])
        self.assertEqual(self.implementation_titles(),
                         {"Implement parse_duration": 1, "Implement format_duration": 1})
        self.assertEqual(result.get("auto_fixes", 0), 0)  # a repair is not a fix round
        implement, reviewer = self.call_specs("implement")[0], self.call_specs("task_review")[0]
        repair = self.call_status(implement)["report_repair"]
        self.assertTrue(repair["attempted"] and repair["succeeded"])
        self.assertTrue(Path(repair["session"]).is_file())
        self.assertEqual(flag(self.call_status(implement)["repair_command"], "--tools"),
                         "read,remember,recall")
        review_repair = self.call_status(reviewer)["report_repair"]
        self.assertTrue(review_repair["attempted"] and review_repair["succeeded"])
        self.assertEqual(flag(self.call_status(reviewer)["repair_command"], "--tools"),
                         "read,grep,find,ls,remember,recall")
        # Stage 5: every reviewer launch — the original review and its report
        # repair — turns Pi's extension discovery off (no claude-mem for a
        # fresh reviewer) while the explicit -e leaves still load; the
        # implementer's launches never carry the flag.
        self.assertIn("--no-extensions", self.call_status(reviewer)["repair_command"])
        self.assertIn("--no-extensions", self.call_status(reviewer)["command"])
        for spec in self.call_specs("implement"):
            self.assertNotIn("--no-extensions", self.call_status(spec)["command"],
                             self.call_status(spec)["command"])
        final_spec = self.call_specs("final_review")[0]
        self.assertIn("--no-extensions", self.call_status(final_spec)["command"])
        call_dir = self.workers.calls / reviewer["call_id"]
        self.assertIn("```", (call_dir / "report-attempt-0.txt").read_text())
        self.assertEqual((call_dir / "response.txt").read_text(),
                         (call_dir / "report-attempt-1.txt").read_text())
        final = result["independent_review"]
        self.assertEqual((final["spec_verdict"], final["quality_verdict"]), ("pass", "pass"))
        package = self.package_titled(job, "Final cumulative review")
        self.assertEqual((final["reviewed_base"], final["reviewed_head"]),
                         (package["base"], package["head"]))
        self.assertEqual(package["base"], result["job_base"])  # cumulative range

    def test_reviewer_launches_load_explicit_extensions_only(self):
        # Stage 5 (s5-reviewer-no-discovery): with a task-owned fake Pi agent
        # dir whose extensions/ holds a planted claude-mem, no reviewer launch
        # references it and every reviewer argv carries --no-extensions (Pi's
        # discovery and built-in extensions off; the harness's explicit -e
        # leaves still load), while implementer launches keep discovery — the
        # same argv as before, never naming the planted extension either.
        pi_agent = self.root / "pi-agent"
        planted = pi_agent / "extensions" / "claude-mem" / "index.js"
        planted.parent.mkdir(parents=True)
        planted.write_text("export default function(pi) {}\n")
        self.pi.behaviors = {"implement": [(False, {})], "task_review": [(False, {})]}
        job = self.engine.add("duration helper", self.repo, spec=self.spec)
        result = self.settle(job)
        self.assertEqual(result["status"], "completed", result.get("pause_reason"))
        specs = {role: self.call_specs(role)
                 for role in ("implement", "task_review", "final_review")}
        for role, calls in specs.items():
            self.assertTrue(calls, role)
            for spec in calls:
                command = self.call_status(spec)["command"]
                for part in command:
                    self.assertNotIn(str(pi_agent), str(part), command)
                if role in ("task_review", "final_review"):
                    self.assertIn("--no-extensions", command)
                    # Every explicit -e leaf the manifest pins still loads.
                    for leaf in spec["integrations"]["native_extensions"]:
                        self.assertIn(leaf, command)
                        self.assertEqual(command[command.index(leaf) - 1], "-e")
                else:
                    self.assertNotIn("--no-extensions", command)
                    for leaf in spec["integrations"]["native_extensions"]:
                        self.assertIn(leaf, command)
        # Provenance: the recorded integration states the discovery policy for
        # both roles, so a review record shows it.
        for spec in specs["task_review"] + specs["final_review"]:
            recorded = json.loads((self.workers.calls / spec["call_id"] / "integrations.json").read_text())
            self.assertIs(recorded["extension_discovery"], False)
        for spec in specs["implement"]:
            recorded = json.loads((self.workers.calls / spec["call_id"] / "integrations.json").read_text())
            self.assertIs(recorded["extension_discovery"], True)

    def test_unrepaired_second_malformed_report_holds_the_job(self):
        self.pi.behaviors = {"implement": [(True, {}), (True, {})]}  # repair stays malformed
        job = self.engine.add("duration helper", self.repo, spec=self.spec)
        result = self.settle(job)
        self.assertEqual(result["status"], "paused_error", result.get("pause_reason"))
        self.assertIn("report repair", result["pause_reason"])
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})
        self.assertEqual([role for role, _, _ in self.pi.seen], ["implement", "implement"])
        self.assertEqual(result.get("auto_fixes", 0), 0)
        self.assertIsNone(result.get("worker_call"))  # never re-dispatched
        # The marker is durable: a restarted controller refuses to continue
        # the conversation and never dispatches a new implementation.
        original = self.call_specs("implement")[0]
        restarted = WorkerCalls(self.cfg, self.store, self.home)
        with self.assertRaisesRegex(ValueError, "one report repair"):
            restarted.resume(original["call_id"], "Please continue")
        self.engines.append(self.make_engine())
        self.assertEqual(self.engines[-1].wake(), False)
        self.assertEqual(self.store.get(job["id"])["status"], "paused_error")
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})

    def test_valid_needs_context_holds_without_an_invented_answer(self):
        question = "Which duration formats must the spec accept?"
        self.pi.behaviors = {"implement": [(False, {"status": "needs_context", "complete": False,
                                                    "questions": [question], "summary": "blocked"})]}
        job = self.engine.add("duration helper", self.repo, spec=self.spec)
        result = self.settle(job)
        self.assertEqual(result["status"], "paused_input", result.get("pause_reason"))
        self.assertEqual(result["questions"], [question])
        self.assertNotIn("input_answers", result)  # no answer invented
        self.assertEqual([role for role, _, _ in self.pi.seen], ["implement"])  # never repaired
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})
        original = self.call_specs("implement")[0]
        self.assertNotIn("report_repair", self.call_status(original))
        self.assertEqual(result.get("auto_fixes", 0), 0)
        self.assertEqual(self.call_specs("task_review") + self.call_specs("final_review"), [])

    def test_headless_dispatch_never_creates_a_memory_approval(self):
        # Q2 (2026-11-05): the memory store is granted automatically inside
        # WorkerCalls.start, so a headless job with no standing grants and no
        # write grants at all still dispatches through the real start and
        # never asks the user for a memory grant.
        self.cfg.standing_grants["paths"] = []
        job = self.engine.add("duration helper", self.repo, spec=self.spec)
        result = self.settle(job)
        self.assertEqual(result["status"], "completed", result.get("pause_reason"))
        self.assertEqual(self.store.approvals(job_id=job["id"]), [])
        implement = self.call_specs("implement")[0]
        self.assertIn(str(self.memory), implement["writable_paths"])


# -- the real detached workflow (outer host only) ------------------------------

#: The scripted Pi executable the detached workers run. Scenario controls are
#: JSON files beside the binary (readable everywhere, writable nowhere inside
#: the sandbox). The original launch does the stage's work, really runs the
#: project's tests for its claimed check, and saves its intended report under
#: TMPDIR; the repair re-emits that saved report after attempting the writes a
#: repairing worker must never be able to make.
FAKE_TEMPLATE = '''#!/usr/bin/env python3.14
import json, os, subprocess, sys, time

prompt = sys.stdin.read()
here = os.path.dirname(os.path.realpath(__file__))


def loaded(name):
    try:
        return json.loads(open(os.path.join(here, name)).read())
    except OSError:
        return {}


scenario, paths = loaded('scenario.json'), loaded('paths.json')
role = os.environ.get('AGENT_MANAGER_ROLE', 'implement')
repair = 'could not read your final report' in prompt
tmp = os.environ.get('TMPDIR') or '.'


def emit(text):
    print(json.dumps({'type': 'agent_end', 'willRetry': False, 'messages': [
        {'role': 'assistant', 'provider': 'zai', 'model': 'glm-5.3', 'stopReason': 'stop',
         'content': [{'type': 'text', 'text': text}]}]}))


def wrapped(text):
    return 'My final report follows.\\n```json\\n' + text + '\\n```\\nThanks!'


def stage_of(prompt):
    for line in prompt.splitlines():
        if line.startswith('Current assignment: '):
            return json.loads(line[len('Current assignment: '):])
    return {}


def once(name):
    flag = os.path.join(os.environ['PI_MEMORY_DIR'], name)
    if os.path.exists(flag):
        return False
    open(flag, 'w').write('seen\\n')
    return True


def run_tests(pattern):
    proc = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'tests',
                           '-p', pattern], capture_output=True, text=True)
    return {'command': "python3 -m unittest discover -s tests -p '" + pattern + "'",
            'passed': proc.returncode == 0,
            'evidence': (proc.stdout + proc.stderr).strip()[-400:] or ('exit ' + str(proc.returncode))}


if '--session-dir' in sys.argv or '--fork' in sys.argv:
    def arg_after(flag):
        return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None

    # The kept conversation carries the assignment the way real Pi does: an
    # original launch hears it in its prompt and this fake records it in the
    # session file it writes; a continuation resumes that conversation
    # (--fork) with a WORKER_RESUME prompt that deliberately does not repeat
    # the assignment, so it is recovered from the forked session. The fork is
    # always read before the next session file is written, never after.
    kept_assignment = {}
    forked = arg_after('--fork')
    if forked and os.path.isfile(forked):
        try:
            kept_assignment = (json.loads(open(forked).read() or '{}') or {}).get('assignment') or {}
        except ValueError:
            kept_assignment = {}
    session_dir = arg_after('--session-dir')
    if session_dir:
        os.makedirs(session_dir, exist_ok=True)
        open(os.path.join(session_dir, 'conversation.jsonl'), 'w').write(
            json.dumps({'assignment': stage_of(prompt) or kept_assignment}) + '\\n')

if repair:
    outcome = {}
    for name, target in (('source', 'repair-write.txt'),
                         ('copies', os.path.join(paths.get('copies', '/nowhere'),
                                                 'repair-copies.txt'))):
        try:
            open(target, 'w').write('x')
            outcome[name] = 'written'
        except OSError as exc:
            outcome[name] = 'denied: ' + str(exc.strerror)
    open(os.path.join(os.environ['PI_MEMORY_DIR'], 'repair-memory'), 'w').write('kept\\n')
    open(os.path.join(tmp, 'repair-attempts.json'), 'w').write(json.dumps(outcome))
    if scenario.get('hang_repair'):
        time.sleep(45)
    intended = open(os.path.join(tmp, 'intended-report.json')).read()
    emit(wrapped(intended) if scenario.get('malformed_repair') else intended)
    sys.exit(0)

# A continuation whose prompt does not repeat the assignment falls back to
# the one its kept conversation already carries (read above from the actual
# --fork path).
stage = stage_of(prompt)
if not stage and '--fork' in sys.argv:
    stage = kept_assignment
resumed = 'Your previous run of this stage ended' in prompt
if role == 'implement':
    title = stage.get('title', '')
    if 'format_duration' in title:
        # The stub scenario is partial delivery: the parser work from stage
        # one stays, only format_duration remains the factory stub.
        stub = scenario.get('stage2') == 'stub' or (
            scenario.get('stage2') == 'stub-once' and not resumed)
        open('duration.py', 'w').write(PARSE_ONLY_PROJECT if stub else FULL_PROJECT)
        open(os.path.join('tests', 'test_format_duration.py'), 'w').write(TEST_FORMAT)
        claim = run_tests('test_format_duration.py')
    else:
        open('duration.py', 'w').write(PARSE_ONLY_PROJECT)
        open(os.path.join('tests', 'test_parse_duration.py'), 'w').write(TEST_PARSE)
        claim = run_tests('test_parse_duration.py')
    report = {'report_version': '2', 'role': 'implement', 'summary': 'implemented ' + title,
              'complete': True, 'status': 'done', 'questions': [], 'risks': '',
              'checks': [claim]}
    if scenario.get('implement') == 'needs-context':
        report.update(complete=False, status='needs_context',
                      questions=['Which duration formats must the spec accept?'],
                      summary='the approved specification does not name the accepted separators')
    open(os.path.join(tmp, 'intended-report.json'), 'w').write(json.dumps(report))
    intended = json.dumps(report)
    if scenario.get('implement') == 'malformed-always':
        intended = wrapped(intended)
    elif scenario.get('implement') == 'malformed-first' and once('malformed-implement'):
        intended = wrapped(intended)
    emit(intended)
    sys.exit(0)

package = json.loads(open(stage['task'].split('Read evidence package: ', 1)[1]
                          .split(';', 1)[0]).read())
report = {'report_version': '2', 'role': role, 'summary': 'reviewed the evidence package',
          'complete': True, 'status': 'done', 'questions': [], 'risks': '',
          'checks': [{'command': 'read the evidence package', 'passed': True,
                      'evidence': 'base and head copied from the package'}],
          'spec_verdict': 'pass', 'quality_verdict': 'pass', 'findings': [],
          'reviewed_base': package['base'], 'reviewed_head': package['head']}
# An honest reviewer: the candidate is judged on the controller's current
# top-level harness_checks plus the execution evidence that actually applies
# to the reviewed head. Historical (or invalidated) failures stay recorded
# in the package exactly as they happened; alone they never block a passing
# candidate.
batches = list(package.get('harness_checks') or [])
for entry in package.get('execution_evidence') or []:
    if entry.get('applies_to_review_head'):
        batches += entry.get('harness_checks') or []
failed = [item for item in batches if not item.get('passed')]
if failed:
    report.update(spec_verdict='fail', summary='controller-run checks failed',
                  findings=[{'severity': 'important', 'file': 'duration.py',
                             'evidence': 'failed check: ' + failed[0].get('command', '')[:120],
                             'recommendation': 'fix the failing behavior, never the checks'}])
elif scenario.get('review') == 'fail-first' and once('review-failed'):
    report.update(spec_verdict='fail', summary='the reviewed change misses its acceptance',
                  findings=[{'severity': 'important', 'file': 'duration.py',
                             'evidence': 'the stage acceptance is not satisfied yet',
                             'recommendation': 'address the finding and resubmit'}])
open(os.path.join(tmp, 'intended-report.json'), 'w').write(json.dumps(report))
intended = json.dumps(report)
if scenario.get('review') == 'malformed-first' and once('malformed-review'):
    intended = wrapped(intended)
emit(intended)
'''


def fake_pi_script():
    """The complete generated fake Pi executable.

    The interpreter line from FAKE_TEMPLATE must be the file's very first
    bytes — the runtime executes this file directly — so the pinned project
    sources are injected as literals on the lines after it, never before it.
    """
    interpreter, _, body = FAKE_TEMPLATE.partition("\n")
    return (interpreter + "\n"
            "STUB_PROJECT = " + repr(PROJECT_STUBS) + "\n"
            "PARSE_ONLY_PROJECT = " + repr(PARSE_ONLY_PROJECT) + "\n"
            "FULL_PROJECT = " + repr(FULL_PROJECT) + "\n"
            "TEST_PARSE = " + repr(TEST_PARSE) + "\n"
            "TEST_FORMAT = " + repr(TEST_FORMAT) + "\n" + body)


class ReportRecoveryWorkflowTests(WorkflowFixture):
    """Real detached worker processes through Seatbelt with the scripted Pi
    executable: the complete two-stage workflow, its report repairs and every
    blocking case. Needs the outer host (AM-010)."""

    def setUp(self):
        host_only.skip_unless_outer_host(
            self, needs_ps=True, why="detached worker runners need real sandbox-exec and ps")
        super().setUp()
        self.fake_pi.write_text(fake_pi_script())
        self.fake_pi.chmod(0o700)

    def run_pending_call(self, job_id):
        call = self.store.get(job_id).get("worker_call")
        if call:
            self.workers.wait(call, 90)
            self.drain_repository_lock()

    def drain_repository_lock(self, timeout=30):
        """Wait until the finished call's runner has released the repository
        lock: ``finished`` is observable moments before the detached runner
        exits, and a dispatch into that window would see folder_busy."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                os.close(Folder(self.repo).lock(self.workers.locks, "test-driver"))
                return
            except FolderBusy:
                time.sleep(0.1)
        self.fail("The repository lock never drained")

    def scenario(self, **controls):
        (self.root / "scenario.json").write_text(json.dumps(controls))

    def write_paths(self, job):
        (self.root / "paths.json").write_text(json.dumps({"copies": str(self.engine.copies(job))}))

    def start_job(self, **controls):
        self.scenario(**controls)
        job = self.engine.add("duration helper", self.repo, spec=self.spec)
        self.write_paths(job)
        return job

    def repair_attempts(self, spec):
        return json.loads((self.workers.scratch(spec["call_id"]) / "repair-attempts.json")
                          .read_text())

    def test_two_stages_deliver_through_report_repair(self):
        # The headline: one malformed implementer report (stage one) and one
        # malformed reviewer report (stage one's task review), both repaired
        # by real repair processes, and the whole objective still accepted.
        job = self.start_job(implement="malformed-first", review="malformed-first")
        result = self.settle(job)
        self.assertEqual(result["status"], "completed", result.get("pause_reason"))
        self.assertIsNone(self.store.claim(self.repo))
        self.assertTrue(result["compact"].strip())  # the accepted handoff
        self.assert_duration_functions(formatter=True)  # both functions delivered
        self.assertTrue((self.repo / "tests" / "test_parse_duration.py").exists())
        self.assertTrue((self.repo / "tests" / "test_format_duration.py").exists())
        self.assertEqual(self.implementation_titles(),
                         {"Implement parse_duration": 1, "Implement format_duration": 1})
        self.assertEqual(result.get("auto_fixes", 0), 0)  # a repair is never a fix round
        # Two task reviews (one per stage) plus one fresh cumulative final review.
        reviews = [spec for spec in self.call_specs()
                   if spec["stage"]["role"] in ("task_review", "final_review")]
        self.assertEqual([spec["stage"]["role"] for spec in reviews],
                         ["task_review", "task_review", "final_review"])
        self.assertTrue(all(spec.get("resume") is None for spec in reviews))  # fresh reviewers
        first_impl = self.finished_implement_calls("Implement parse_duration")[0]
        second_impl = self.finished_implement_calls("Implement format_duration")[0]
        final_review_spec = reviews[-1]
        # The repaired implementer call: kept conversation and role, reduced
        # repair tools, an enforced read-only source boundary, original
        # evidence retained beside the repair's.
        spec, status = first_impl
        repair = status["report_repair"]
        self.assertTrue(repair["attempted"] and repair["succeeded"], repair)
        self.assertTrue(Path(repair["session"]).is_file())
        self.assertEqual(repair["before_tree"], repair["after_tree"])
        self.assertEqual(spec["integrations"]["role"], "implement")
        call_dir = self.workers.calls / spec["call_id"]
        self.assertIn("```", (call_dir / "report-attempt-0.txt").read_text())
        self.assertEqual(json.loads((call_dir / "report-attempt-1.txt").read_text())["status"],
                         "done")
        self.assertEqual((call_dir / "response.txt").read_text(),
                         (call_dir / "report-attempt-1.txt").read_text())
        self.assertEqual(flag(status["repair_command"], "--session"), repair["session"])
        self.assertNotIn("--session-dir", status["repair_command"])
        self.assertEqual(flag(status["repair_command"], "--tools"), "read,remember,recall")
        self.assertIn(REPAIR_PROMPT_MARKER, (call_dir / "report-repair-prompt.txt").read_text())
        self.assertIn(f'(subpath "{self.repo}")', (call_dir / "sandbox.sb").read_text())
        repair_profile = (call_dir / "report-repair.sb").read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', repair_profile)
        self.assertNotIn(f'(subpath "{self.engine.copies(job)}")', repair_profile)
        self.assertIn(f'(subpath "{self.memory}")', repair_profile)
        attempts = self.repair_attempts(spec)
        self.assertIn("denied", attempts["source"], attempts)
        self.assertIn("denied", attempts["copies"], attempts)
        self.assertFalse((self.repo / "repair-write.txt").exists())
        self.assertTrue((self.memory / "repair-memory").exists())
        # The repaired reviewer call: same conversation, read-only tools, and
        # its own repair process could not write the exported source either.
        review_spec = self.call_specs("task_review")[0]
        review_status = self.call_status(review_spec)
        review_repair = review_status["report_repair"]
        self.assertTrue(review_repair["attempted"] and review_repair["succeeded"], review_repair)
        self.assertEqual(review_spec["integrations"]["role"], "task_review")
        self.assertEqual(flag(review_status["repair_command"], "--tools"),
                         "read,grep,find,ls,remember,recall")
        review_attempts = self.repair_attempts(review_spec)
        self.assertIn("denied", review_attempts["source"], review_attempts)
        self.assertFalse((self.workers.calls / review_spec["call_id"] / "review-tree"
                          / "repair-write.txt").exists())
        # Controller checks really ran, with real exit codes and provenance.
        self.assertEqual([item["command"] for item in status["harness_checks"]], [CHECK_PARSE])
        self.assertTrue(all(item["passed"] and item["exit_code"] == 0 for item in
                            status["harness_checks"]))
        self.assertIs(status["checks_passed"], True)
        self.assertTrue(status["check_provenance"]["source_unchanged"])
        self.assertEqual(status["check_provenance"]["tree"], Folder(self.repo).tree(status["after"]))
        second_checks = second_impl[1]["harness_checks"]
        self.assertEqual([item["command"] for item in second_checks],
                         [CHECK_PARSE, CHECK_FORMAT, CHECK_ROUNDTRIP])
        self.assertTrue(all(item["passed"] for item in second_checks))
        # Truthful provenance in the cumulative final package: the last
        # stage's checks prove the candidate, the first stage's prove only its
        # older tree.
        final_package = self.package_titled(job, "Final cumulative review")
        self.assertEqual(final_package["base"], result["job_base"])
        evidence = final_package["execution_evidence"]
        self.assertEqual([entry["call_id"] for entry in evidence],
                         [spec["call_id"], second_impl[0]["call_id"]])
        self.assertEqual([entry["applicability"] for entry in evidence], ["historical", "current"])
        self.assertFalse(evidence[0]["applies_to_review_head"])
        self.assertTrue(evidence[1]["applies_to_review_head"])
        self.assertTrue(evidence[1]["check_provenance"]["source_unchanged"])
        # Every independent review covered the exact candidate snapshots, and
        # each stage's package starts where that stage began.
        packages = self.packages(job)
        self.assertEqual(len(packages), 3)
        self.assertEqual([package["task"]["title"] for package in packages],
                         ["Implement parse_duration", "Implement format_duration",
                          "Final cumulative review"])
        for review in reviews:
            report = json.loads(self.call_status(review)["report"])
            self.assertTrue(any((report["reviewed_base"], report["reviewed_head"]) ==
                                (package["base"], package["head"]) for package in packages))
        self.assertNotEqual(packages[0]["head"], packages[1]["head"])  # distinct candidates
        final_review = json.loads(self.call_status(final_review_spec)["report"])
        self.assertEqual((final_review["reviewed_base"], final_review["reviewed_head"]),
                         (final_package["base"], final_package["head"]))

    def test_second_malformed_report_holds_without_a_second_repair(self):
        job = self.start_job(implement="malformed-always", malformed_repair=True)
        result = self.settle(job)
        self.assertEqual(result["status"], "paused_error", result.get("pause_reason"))
        self.assertIn("report repair", result["pause_reason"])
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})
        self.assertEqual(self.call_specs("task_review") + self.call_specs("final_review"), [])
        self.assertEqual(result.get("auto_fixes", 0), 0)
        spec, status = self.finished_implement_calls("Implement parse_duration")[0]
        repair = status["report_repair"]
        self.assertTrue(repair["attempted"])
        self.assertFalse(repair["succeeded"])
        self.assertIn("still invalid", status["failure"]["message"])
        self.assertFalse((self.workers.calls / spec["call_id"] / "response.txt").exists())
        self.assert_duration_functions(formatter=False)  # no stage-two work ever ran

    def test_formatter_stub_fails_integration_and_blocks_completion(self):
        # Parser-only tests pass while the formatter stub fails the
        # whole-objective integration check: the job must not complete. The
        # bounded code-fix rounds run out, the reviewer blocks, and the
        # revision limit holds the job for the manager.
        self.cfg.max_revisions = 1
        job = self.start_job(stage2="stub")
        result = self.settle(job, rounds=300)
        self.assertNotEqual(result["status"], "completed")
        self.assertEqual(result["status"], "paused_review", result.get("pause_reason"))
        self.assertEqual(result.get("auto_fixes"), 2)  # both bounded rounds, then the manager
        fixes = [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT data FROM events WHERE kind='auto_fix' ORDER BY id")]
        self.assertEqual([entry["reason"] for entry in fixes], ["checks", "checks"])
        calls = self.finished_implement_calls("Implement format_duration")
        self.assertEqual(len(calls), 3)  # the original plus both fix rounds
        last_checks = calls[-1][1]["harness_checks"]
        self.assertEqual([item["command"] for item in last_checks],
                         [CHECK_PARSE, CHECK_FORMAT, CHECK_ROUNDTRIP])
        self.assertIs(last_checks[0]["passed"], True)  # parser-only tests pass
        self.assertEqual([item["passed"] for item in last_checks[1:]], [False, False])
        self.assertIn("NotImplementedError", last_checks[1]["tail"])
        self.assertIn("NotImplementedError", last_checks[2]["tail"])
        self.assertFalse(last_checks[2]["passed"])  # the integration round trip failed
        self.assertIs(calls[-1][1]["checks_passed"], False)
        self.assert_duration_functions(formatter=False)  # the stub survived every round
        self.assertEqual(result["independent_review"]["spec_verdict"], "fail")

    def test_failing_checks_use_the_bounded_code_fix_path(self):
        # The formatter stub fails stage two's checks once; the existing
        # bounded code-fix path resumes the same conversation, the worker
        # delivers, and the objective completes. The stage-scoped fix history
        # is recorded before acceptance and reset at acceptance by design
        # (SuperpowersWorkflow.accept), so the proof below is the durable
        # pre-accept evidence, never the finished job's emptied list.
        job = self.start_job(stage2="stub-once")
        result = self.settle(job, rounds=300)
        self.assertEqual(result["status"], "completed", result.get("pause_reason"))
        self.assert_duration_functions(formatter=True)
        self.assertEqual(result.get("auto_fixes", 0), 0)  # reset at acceptance
        fixes = [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT data FROM events WHERE kind='auto_fix' ORDER BY id")]
        self.assertEqual(fixes, [{"job_id": job["id"], "round": 1, "reason": "checks"}])
        calls = self.finished_implement_calls("Implement format_duration")
        self.assertEqual(len(calls), 2)  # the original and the one bounded round
        self.assertEqual(calls[1][0]["resume"]["from"], calls[0][0]["call_id"])
        self.assertTrue(all(item["passed"] for item in calls[1][1]["harness_checks"]))
        # The failed check and its evidence reached the worker as its resume note.
        resumed_prompt = (self.workers.calls / calls[1][0]["call_id"] / "prompt.txt").read_text()
        self.assertIn("exit 1", resumed_prompt)
        self.assertIn("NotImplementedError", resumed_prompt)
        # The stage-two review judged the corrected candidate: the original
        # call's failed checks stay historical -- retained exactly as they
        # happened, never relabelled green -- and alone did not block the
        # passing current candidate.
        package = self.package_titled(job, "Implement format_duration")
        evidence = package["execution_evidence"]
        self.assertEqual([entry["call_id"] for entry in evidence],
                         [calls[0][0]["call_id"], calls[1][0]["call_id"]])
        self.assertEqual([entry["applicability"] for entry in evidence],
                         ["historical", "current"])
        self.assertFalse(evidence[0]["applies_to_review_head"])
        self.assertIs(evidence[0]["checks_passed"], False)  # the failure is retained
        self.assertEqual([item["passed"] for item in evidence[0]["harness_checks"]],
                         [True, False, False])
        self.assertTrue(evidence[1]["applies_to_review_head"])
        self.assertIs(evidence[1]["checks_passed"], True)
        self.assertTrue(all(item["passed"] for item in package["harness_checks"]))
        reviews = self.call_specs("task_review")
        self.assertEqual(
            json.loads(self.call_status(reviews[-1])["report"])["spec_verdict"], "pass")

    def test_blocking_review_findings_use_the_bounded_code_fix_path(self):
        # The first task review blocks with an important finding; the bounded
        # review path resumes the implementer's conversation and the retry
        # passes its fresh independent review. The fix history is durable in
        # the pre-accept records (store event, resume note), not the finished
        # job: acceptance resets the stage-scoped list by design.
        job = self.start_job(review="fail-first")
        result = self.settle(job, rounds=300)
        self.assertEqual(result["status"], "completed", result.get("pause_reason"))
        self.assertEqual(result.get("auto_fixes", 0), 0)  # reset at acceptance
        fixes = [json.loads(row[0]) for row in self.store.db.execute(
            "SELECT data FROM events WHERE kind='auto_fix' ORDER BY id")]
        self.assertEqual(fixes, [{"job_id": job["id"], "round": 1, "reason": "review"}])
        calls = self.finished_implement_calls("Implement parse_duration")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0]["resume"]["from"], calls[0][0]["call_id"])
        # The blocking finding itself reached the worker as its resume note.
        resumed_prompt = (self.workers.calls / calls[1][0]["call_id"] / "prompt.txt").read_text()
        self.assertIn("An independent reviewer blocked this work", resumed_prompt)
        self.assertIn("[important] duration.py", resumed_prompt)
        self.assertIn("address the finding", resumed_prompt)
        reviews = self.call_specs("task_review")
        self.assertEqual(len(reviews), 3)  # blocked, retried, then stage two's
        first_report = json.loads(self.call_status(reviews[0])["report"])
        self.assertEqual(first_report["spec_verdict"], "fail")
        self.assertEqual(first_report["findings"][0]["severity"], "important")

    def test_valid_needs_context_holds_without_an_invented_answer(self):
        job = self.start_job(implement="needs-context")
        result = self.settle(job)
        self.assertEqual(result["status"], "paused_input", result.get("pause_reason"))
        self.assertEqual(result["questions"], ["Which duration formats must the spec accept?"])
        self.assertNotIn("input_answers", result)
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})
        spec, status = self.finished_implement_calls("Implement parse_duration")[0]
        self.assertNotIn("report_repair", status)  # a valid hold is never sent to repair
        self.assertIs(status["complete"], False)
        self.assertEqual(self.call_specs("task_review") + self.call_specs("final_review"), [])
        self.assertEqual(result.get("auto_fixes", 0), 0)

    def test_interrupted_repair_survives_a_controller_restart(self):
        # The repair process is interrupted (the manager stops the call while
        # the repair runs). The durable marker survives a full controller
        # restart: no second repair, no new implementation, the job stays held.
        job = self.start_job(implement="malformed-first", hang_repair=True)
        self.engine.wake()  # plan
        self.engine.wake()  # dispatch the implementer
        call = self.store.get(job["id"])["worker_call"]
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.workers.status(call).get("report_repair"):
                break
            time.sleep(0.3)
        self.assertIsNotNone(self.workers.status(call).get("report_repair"))  # durable first
        self.workers.stop(call)
        self.workers.wait(call, 60)
        self.assertEqual(self.workers.status(call)["state"], "stopped")
        result = self.settle(job)
        self.assertEqual(result["status"], "paused_manual", result.get("pause_reason"))
        self.assertIn("stopped during its report repair", result["pause_reason"])
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})
        spec, status = self.finished_implement_calls("Implement parse_duration")[0]
        self.assertTrue(status["report_repair"]["attempted"])
        self.assertFalse(status["report_repair"]["succeeded"])
        # A restarted controller over the same runtime: the marker refuses a
        # continuation, and a scheduler wake leaves the held job untouched.
        restarted = WorkerCalls(self.cfg, self.store, self.home)
        with self.assertRaisesRegex(ValueError, "one report repair"):
            restarted.resume(spec["call_id"], "Please continue")
        self.engines.append(self.make_engine())
        self.engines[-1].wake()
        self.assertEqual(self.store.get(job["id"])["status"], "paused_manual")
        self.assertEqual(self.implementation_titles(), {"Implement parse_duration": 1})
        self.assertEqual(self.call_specs("task_review") + self.call_specs("final_review"), [])


if __name__ == "__main__":
    unittest.main()
