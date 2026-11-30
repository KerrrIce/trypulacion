import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from agent_harness import cli, hook_install, manager_profile
from agent_harness.config import Config as DefaultConfig, parse_supervisor
from tests.profile_fixtures import LegacyConfig
Config = LegacyConfig
from agent_harness.contract import PLAN_SCHEMA, REVIEW_SCHEMA, validate
from agent_harness.engine import Engine, LiveProcessBusy, load_plan, quota_window
from agent_harness.folder import REF_PREFIX, Folder
from agent_harness.providers import ProviderError, error_from
from agent_harness.store import Store

TOOLS = ["read", "bash", "edit", "write"]
STAGE = {"title": "Implement greeting", "task": "Create greeting.txt with hello", "acceptance": "Greeting equals hello",
         "worker_tools": TOOLS, "required_tools": [], "worker_cwd": "", "worker_runtime": "pi"}
PLAN = {"stages": [STAGE], "permission_requests": []}
REPORT = {"summary": "Created greeting", "complete": True, "checks": [
    {"command": "cat greeting.txt", "passed": True, "evidence": "hello"}], "risks": "none"}
REVIEW = {"verdict": "approve", "feedback": "Verified", "handoff": "Greeting delivered and checked.",
          "worker_tools": TOOLS, "required_tools": [], "worker_cwd": "", "remaining_stages": [],
          "permission_requests": []}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True, capture_output=True).stdout.strip()


def review(**changes):
    return {**json.loads(json.dumps(REVIEW)), **changes}


class FakeProviders:
    """Supervisor models and usage greetings, answering from scripted decisions."""

    def __init__(self, now):
        self.now = now
        self.calls, self.greetings = [], []
        self.failures = {}
        self.plan = json.loads(json.dumps(PLAN))
        self.reviews = []
        self.reset_offsets = {"codex": 100, "claude": 200}
        self.blocked = {}
        self.last_denials, self.next_denials = [], []
        self.edit_on_review = None

    def quota(self, provider):
        if provider not in ("codex", "claude"):
            raise ProviderError(f"No quota metadata reader for {provider}")
        reset = self.now() + self.reset_offsets[provider]
        if provider == "codex":
            return {"rateLimits": {"primary": {"resetsAt": reset, "usedPercent": 100 if self.blocked.get(provider) else 1}}}
        return {"reset_at": reset, "blocked_until": reset if self.blocked.get(provider) else None}

    def greet_for_quota(self, provider, model, effort, cwd):
        self.greetings.append((provider, model, effort))
        if provider == "zai" and self.blocked.get("zai"):
            raise ProviderError("rate limit exceeded", exhausted=True, reset_at=self.now() + 150)
        failure = self.failures.pop((provider, "quota_probe"), None)
        if failure:
            raise failure
        return "hello"

    def invoke(self, provider, role, effort, prompt, cwd, schema=None, model=None, tools=None, boundary=None,
              parity=True, mcp_servers=()):
        self.calls.append({"provider": provider, "role": role, "effort": effort, "model": model,
                           "boundary": boundary, "prompt": prompt, "schema": schema,
                           "parity": parity, "mcp_servers": tuple(mcp_servers)})
        self.last_denials, self.next_denials = self.next_denials, []
        failure = self.failures.pop((provider, role), None)
        if failure:
            raise failure
        if schema is PLAN_SCHEMA:
            return json.dumps(self.plan)
        if self.edit_on_review:
            (Path(cwd) / self.edit_on_review).write_text("manager fix\n")
        return json.dumps(self.reviews.pop(0) if self.reviews else REVIEW)

    def managers(self):
        return [call for call in self.calls if call["role"] == "manager"]


class FakeWorkers:
    """Worker calls that finish at once, with real snapshots of the folder."""

    def __init__(self, root):
        self.root = root
        self.calls = root / "calls"
        self.scratch_root = root / "scratch"
        self.calls.mkdir(parents=True)
        self.started, self.outcomes, self.stopped = [], [], []
        self.status_by = {}

    def runtimes(self, folder=None):
        return [self.root / "runtime"]

    def start(self, folder, stage, tools=None, requires=(), cwd=None, grants=(), effort=None, job=None,
              since=None, runtime=None):
        self.started.append({"folder": folder, "stage": stage, "tools": tools, "requires": list(requires),
                             "cwd": cwd, "grants": list(grants), "job": job, "since": since,
                             "runtime": runtime})
        outcome = self.outcomes.pop(0) if self.outcomes else {}
        if "refuse" in outcome:
            return outcome["refuse"]
        folder = Folder(folder)
        call_id = uuid.uuid4().hex[:12]
        base = folder.snapshot(f"{REF_PREFIX}/{call_id}/base", "base", self.scratch_root / call_id, since=since)
        for name, content in outcome.get("files", {outcome.get("file", "greeting.txt"):
                                                   outcome.get("content", "hello\n")}).items():
            (folder.path / name).write_text(content)
        after = folder.snapshot(f"{REF_PREFIX}/{call_id}/after", "after", self.scratch_root / call_id, since=base)
        self.status_by[call_id] = {"call_id": call_id, "state": outcome.get("state", "finished"),
                                   "report": json.dumps(REPORT), "failure": outcome.get("failure"),
                                   "after": after, "changed": folder.diff(base, after, stat=True)}
        return {"status": "started", "call_id": call_id, "base": base}

    def status(self, call_id):
        return dict(self.status_by[call_id])

    def trace(self, call_dir, limit):
        return ["- bash: echo hello > greeting.txt -> ok"]

    def graph_refs(self, call_ids):
        # Fake calls never carry a graph record (stage 5 archives get []).
        return []

    def stop(self, call_id):
        self.stopped.append(call_id)
        self.status_by[call_id]["state"] = "stopped"


def ensure_user_session(case):
    """Run a test's approval and install decisions as the user, not a job.

    The CLI and the installer refuse approvals and installs from inside a
    manager job (AGENT_MANAGER_JOB names it); that guard is intentional and
    covered by test_only_the_user_decides. Tests of the user's side of those
    decisions must not depend on where the suite itself runs, so clear the
    variable for the test's duration and restore it afterwards.
    """
    saved = os.environ.pop("AGENT_MANAGER_JOB", None)
    if saved is not None:

        def restore():
            os.environ["AGENT_MANAGER_JOB"] = saved

        case.addCleanup(restore)


def isolated_host_configs(case, root):
    """Temp host configurations and fake supervisor CLIs for the case's duration.

    A headless manager consult resolves `manager_profile.resolve_profile` before
    every parity launch (Stage 5 Task 1c); these suites must never read the real
    ~/.codex or ~/.claude while doing it, and the resolution's host-CLI probe
    must not depend on which machines have the real CLIs installed.
    """
    configs = root / "host-configs"
    (configs / "codex").mkdir(parents=True, exist_ok=True)
    (configs / "claude").mkdir(parents=True, exist_ok=True)
    bins = root / "hostbin"
    bins.mkdir(exist_ok=True)
    for name, line in (("codex", "codex-cli 0.166.0"), ("claude", "2.1.5 (Claude Code)")):
        script = bins / name
        script.write_text("#!/bin/sh\nprintf '%s\\n' " + repr(line) + "\n")
        script.chmod(0o755)
    patcher = mock.patch.dict(os.environ, {"CODEX_HOME": str(configs / "codex"),
                                           "CLAUDE_CONFIG_DIR": str(configs / "claude"),
                                           "PATH": f"{bins}:{os.environ['PATH']}"})
    patcher.start()
    case.addCleanup(patcher.stop)
    return configs


class HarnessTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Task 3c: the engine's manager consult resolves profiles, which
        # health-probe claude-mem; the closed port keeps every resolve
        # hermetic (never the real worker that may run on the host).
        from tests.test_claude_mem import pin_closed_port
        pin_closed_port(self)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.outside = self.root / "outside"
        for path in (self.repo, self.outside):
            path.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("Test project\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")
        self.now = time.time()
        self.clock = lambda: self.now
        self.store = Store(self.root / "runtime")
        self.cfg = LegacyConfig()
        self.providers = FakeProviders(self.clock)
        self.workers = FakeWorkers(self.root)
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers, self.clock)
        isolated_host_configs(self, self.root)

    def tearDown(self):
        if self.engine.timer:
            self.engine.timer.cancel()
        self.store.db.close()
        self.tmp.cleanup()

    def submit(self, **options):
        job = self.engine.add("Create greeting", self.repo, **options)
        self.providers.greetings.clear()
        return job

    def finish(self, job, rounds=20):
        for _ in range(rounds):
            if not self.engine.wake():
                break
        return self.store.get(job["id"])


class EngineTests(HarnessTestCase):
    def test_default_model_error_names_cli_defaults(self):
        self.providers.failures[("claude", "quota_probe")] = ProviderError("login failed")
        with self.assertRaises(ValueError) as failure:
            self.engine.validate_supervisors([{"provider": "claude", "model": None, "effort": None}])
        self.assertIn("CLI default", str(failure.exception))
        self.assertNotIn("None", str(failure.exception))

    def test_submit_accepts_cli_default_manager_identity(self):
        binary = self.root / "claude"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        self.cfg = DefaultConfig(claude_bin=str(binary))
        self.engine.cfg = self.cfg
        self.cfg.integration_mode = "superpowers"
        job = self.engine.add("Use CLI default", self.repo)
        self.assertEqual(job["supervisor"], {"provider": "claude", "model": None, "effort": None})

    def test_job_runs_in_place_and_completes(self):
        head = git(self.repo, "rev-parse", "HEAD")
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual((self.repo / "greeting.txt").read_text(), "hello\n")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main")
        self.assertTrue((self.store.root / "stages" / job["id"] / "001.json").exists())
        self.assertTrue(git(self.repo, "rev-parse", f"{REF_PREFIX}/{job['id']}/stage-001"))
        self.assertIsNone(self.store.claim(self.repo))
        started = self.workers.started[0]
        self.assertEqual(started["job"], job["id"])
        self.assertEqual(started["tools"], TOOLS)
        self.assertIn(str(self.engine.copies(job)), started["grants"])
        self.assertIn("Overall objective: Create greeting", started["stage"]["context"])

    def test_supervisor_runs_the_users_model_inside_the_boundary(self):
        spec = {"provider": "codex", "model": "gpt-6-sol", "effort": "medium"}
        job = self.submit(supervisor=spec, failover=None)
        self.finish(job)
        managers = self.providers.managers()
        self.assertEqual({(c["provider"], c["model"], c["effort"]) for c in managers}, {("codex", "gpt-6-sol", "medium")})
        boundary = managers[0]["boundary"]
        self.assertEqual(boundary.folder, self.repo)
        self.assertEqual(boundary.job, job["id"])
        self.assertIn(self.repo / ".git" / "hooks", boundary.protected_dirs)
        self.assertIn(self.root / "runtime", boundary.protected_dirs)
        self.assertIn(self.repo / ".git" / "config", boundary.protected_files)

    def test_intake_greets_the_chosen_models_and_refuses_unusable_ones(self):
        self.engine.add("Create greeting", self.repo,
                        supervisor={"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"})
        self.assertIn(("claude", "claude-sonnet-5-5", "medium"), self.providers.greetings)
        self.assertIn(("codex", "gpt-6-sol", "high"), self.providers.greetings)
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q")
        self.providers.failures[("claude", "quota_probe")] = ProviderError("model not found: claude-nope")
        with self.assertRaisesRegex(ValueError, "not usable"):
            self.engine.add("x", other, supervisor={"provider": "claude", "model": "claude-nope", "effort": "high"})
        self.assertIsNone(self.store.claim(other))

    def test_drained_supervisor_fails_over_to_the_configured_one(self):
        self.providers.blocked["claude"] = True
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual({c["provider"] for c in self.providers.managers()}, {"codex"})
        self.assertEqual(job["answered_by"]["provider"], "codex")

    def test_pinned_job_waits_for_its_supervisor(self):
        self.providers.blocked["claude"] = True
        job = self.finish(self.submit(pinned=True))
        self.assertEqual(job["status"], "paused_usage")
        self.assertEqual(job["paused_provider"], "claude")
        self.assertEqual(job["resume_at"], self.now + 200)
        self.assertEqual(self.providers.managers(), [])
        self.providers.blocked["claude"] = False
        self.now += 201
        self.assertEqual(self.finish(job)["status"], "completed")

    def test_exhaustion_mid_call_continues_on_the_failover(self):
        self.providers.failures[("claude", "manager")] = ProviderError("usage_limit_reached", exhausted=True,
                                                                       reset_at=self.now + 300)
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual([c["provider"] for c in self.providers.managers()][:2], ["claude", "codex"])
        self.assertEqual(self.store.meta("quota_claude")["blocked_until"], self.now + 300)

    def test_drained_worker_stops_every_job(self):
        self.providers.blocked["zai"] = True
        job = self.finish(self.submit())
        self.assertEqual((job["status"], job["paused_provider"]), ("paused_usage", "zai"))
        self.assertEqual(self.workers.started, [])

    def test_a_drained_worker_with_a_configured_fallback_keeps_jobs_running(self):
        # Item 4b-6: the engine's worker readiness check accepts the
        # fallback when the primary is drained — the codex fallback account
        # is usable, so the job keeps running instead of pausing for the
        # zai reset (the worker start itself switches to the fallback).
        self.cfg.roles = {"worker": {"fallback": {"runtime": "codex",
                                                  "model": "gpt-6.1-terra",
                                                  "effort": "high"}}}
        self.providers.blocked["zai"] = True
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed", job)
        self.assertTrue(self.workers.started)

    def test_job_ready_gates_on_the_fallback_account_while_the_primary_is_drained(self):
        self.cfg.roles = {"worker": {"fallback": {"runtime": "codex",
                                                  "model": "gpt-6.1-terra",
                                                  "effort": "high"}}}
        self.store.set_meta("quota_zai", {"reset_at": self.now + 150,
                                           "blocked_until": self.now + 150,
                                           "source": "provider_error"})
        states = {"zai": {"ready": self.now + 150, "reset": self.now + 150,
                          "estimate": False, "error": None},
                  "codex": {"ready": None, "reset": self.now + 100,
                            "estimate": False, "error": None}}
        job = self.submit()
        # The primary is drained but the fallback account is usable now.
        self.assertEqual(self.engine.job_ready(job, states, self.now), (self.now, set()))
        # The fallback drained too: the job waits on the fallback's window,
        # and an estimated reset names that account.
        states["codex"] = {"ready": self.now + 100, "reset": self.now + 100,
                           "estimate": True, "error": None}
        self.assertEqual(self.engine.job_ready(job, states, self.now),
                         (self.now + 100, {"codex"}))
        # Review 2d263844b623 finding 2: the primary resetting FIRST wins —
        # the job wakes at the earliest cooldown end (the switch then picks
        # the primary for the next call), never the fallback's later window.
        states["zai"] = {"ready": self.now + 80, "reset": self.now + 80,
                         "estimate": True, "error": None}
        self.assertEqual(self.engine.job_ready(job, states, self.now),
                         (self.now + 80, {"zai"}))
        # Without a fallback, today's behaviour: the primary's window waits.
        self.cfg.roles = None
        self.assertEqual(self.engine.job_ready(job, states, self.now)[0], self.now + 80)

    @mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.useConfigOnly",
                                 "GIT_CONFIG_VALUE_0": "true"})
    def test_a_broken_project_roles_file_holds_only_its_own_job(self):
        # Review 2d263844b623 finding 1: a job whose project .trypulacion/
        # config.json cannot be read is held with the error; the scheduler
        # loop (timer arming and the runnable gate) keeps running for every
        # other job instead of raising past them.
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        git(other, "config", "user.name", "Test")
        git(other, "config", "user.email", "test@example.invalid")
        (other / "README.md").write_text("Other project\n")
        git(other, "add", ".")
        git(other, "commit", "-qm", "i")
        broken = self.submit()  # its configuration breaks AFTER intake
        healthy = self.engine.add("Second greeting", other)
        (self.repo / ".trypulacion").mkdir()
        (self.repo / ".trypulacion" / "config.json").write_text("{not json")
        outcome = self.finish(healthy)
        self.assertEqual(outcome["status"], "completed", outcome)
        held = self.store.get(broken["id"])
        self.assertEqual(held["status"], "paused_config", held)
        self.assertIn("config.json", held["pause_reason"])
        self.assertIn("not readable JSON", held["pause_reason"])

    def test_the_timer_watches_the_fallback_account_too(self):
        self.cfg.roles = {"worker": {"fallback": {"runtime": "codex",
                                                  "model": "gpt-6.1-terra",
                                                  "effort": "high"}}}
        self.engine.arm_timer()
        self.assertIn("codex", self.store.meta("timer")["providers"])
        self.assertIn("zai", self.store.meta("timer")["providers"])

    def test_timer_wakes_at_the_earliest_moment_a_job_can_run(self):
        self.providers.blocked.update(claude=True, codex=True)
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "paused_usage")
        timer = self.store.meta("timer")
        # Codex (the failover) resets first, so the job can continue then.
        self.assertEqual((timer["kind"], timer["at"]), ("usage_reset", self.now + 100))
        self.assertEqual(job["resume_at"], self.now + 100)

    def test_running_worker_call_is_polled_not_gated(self):
        self.workers.outcomes.append({"state": "running"})
        job = self.submit()
        self.engine.wake()  # plan
        self.engine.wake()  # dispatch
        call = self.store.get(job["id"])["worker_call"]
        self.store.set_meta("quota_zai", {"reset_at": self.now + 150, "blocked_until": self.now + 150,
                                          "source": "provider_error"})
        self.engine.wake()
        self.assertEqual(self.store.get(job["id"])["status"], "running")
        self.assertTrue(self.engine.busy())
        self.workers.status_by[call]["state"] = "finished"
        self.engine.wake()
        self.assertEqual(self.store.get(job["id"])["phase"], "review")

    def test_restart_resumes_polling_a_detached_call(self):
        self.workers.outcomes.append({"state": "running"})
        job = self.submit()
        self.engine.wake()
        self.engine.wake()
        call = self.store.get(job["id"])["worker_call"]
        self.engine.timer.cancel()
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers, self.clock)
        self.workers.status_by[call]["state"] = "finished"
        self.assertEqual(self.finish(job)["status"], "completed")
        self.assertEqual(len(self.workers.started), 1)

    def test_plan_from_an_interactive_session_skips_planning(self):
        plan = {"stages": [{"title": "Write it", "task": "Create greeting.txt", "acceptance": "it exists",
                            "context": "Decided in session"}]}
        job = self.finish(self.submit(plan=plan))
        self.assertEqual(job["status"], "completed")
        self.assertFalse(any(c["schema"] is PLAN_SCHEMA for c in self.providers.calls))
        self.assertIn("Decided in session", self.workers.started[0]["stage"]["task"])

    def test_revise_then_approve(self):
        self.providers.reviews = [review(verdict="revise", feedback="Add a newline check", worker_tools=["read", "edit"]),
                                  review()]
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual(len(self.workers.started), 2)
        self.assertEqual(self.workers.started[1]["tools"], ["read", "edit"])
        self.assertIn("Add a newline check", self.workers.started[1]["stage"]["context"])

    def test_replan_replaces_the_rest_of_the_plan(self):
        second = {**STAGE, "title": "Second approach"}
        self.providers.reviews = [review(verdict="replan", remaining_stages=[second, {**STAGE, "title": "Polish"}]),
                                  review(), review()]
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual([s["title"] for s in job["stages"]], ["Second approach", "Polish"])

    def test_revision_limit_holds_the_job(self):
        self.providers.reviews = [review(verdict="revise", feedback="again")] * 5
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "paused_review")
        self.assertEqual(len(self.workers.started), self.cfg.max_revisions)

    def test_acceptance_gate_needs_a_handoff(self):
        self.providers.reviews = [review(handoff=""), review()]
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual(len(self.workers.started), 2)

    def test_supervisor_edits_become_part_of_the_stage(self):
        self.providers.edit_on_review = "fix.txt"
        job = self.finish(self.submit())
        archive = json.loads((self.store.root / "stages" / job["id"] / "001.json").read_text())
        self.assertTrue(archive["supervisor_edited"])
        self.assertIn("fix.txt", git(self.repo, "ls-tree", "-r", "--name-only", archive["accepted"]))

    def test_a_new_ignore_rule_is_not_reviewed_as_a_deletion(self):
        (self.repo / ".DS_Store").write_bytes(b"\0" * 64)
        self.workers.outcomes = [{"files": {".gitignore": ".DS_Store\n"}}, {"files": {"notes.txt": "n\n"}}]
        self.providers.reviews = [review(verdict="revise", feedback="add notes"), review()]
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        reviews = [json.loads(call["prompt"].split("\nINPUT DATA:\n", 1)[1])["evidence"]
                   for call in self.providers.managers() if call["schema"] is REVIEW_SCHEMA]
        self.assertEqual(len(reviews), 2)
        for evidence in reviews:
            self.assertNotIn("deleted file mode", evidence["diff"])
            self.assertEqual(evidence["ignore_changes"]["ignored_kept"]["paths"], [".DS_Store"])
        first_review = git(self.repo, "rev-parse", f"{REF_PREFIX}/{job['id']}/stage-001-r0")
        self.assertEqual([call["since"] for call in self.workers.started], [None, first_review])
        archive = json.loads((self.store.root / "stages" / job["id"] / "001.json").read_text())
        self.assertFalse(archive["supervisor_edited"])

    def test_boundary_denials_reach_the_next_decision(self):
        self.providers.reviews = [review(verdict="revise", feedback="retry"), review()]
        self.providers.next_denials = [{"tool_name": "Write", "tool_input": {"file_path": "/etc/x"}}]
        job = self.submit()
        self.engine.wake()  # plan, with the denial
        self.finish(job)
        self.assertIn("/etc/x", self.providers.managers()[1]["prompt"])

    def test_one_job_per_repository(self):
        job = self.submit()
        with self.assertRaisesRegex(ValueError, "already works"):
            self.engine.add("again", self.repo)
        self.finish(job)
        self.engine.add("again", self.repo)

    def test_transient_worker_failure_backs_off_and_retries(self):
        self.workers.outcomes.append({"state": "failed", "failure": {"kind": "lost", "message": "runner died"}})
        job = self.submit()
        for _ in range(4):
            self.engine.wake()
        job = self.store.get(job["id"])
        self.assertEqual(job["status"], "paused_transient")
        self.now += 61
        self.assertEqual(self.finish(job)["status"], "completed")

    def test_live_orphan_blocks_recovery_and_watcher_defers(self):
        self.store.set_meta("active_process", {"pid": os.getpid(), "call_id": "x"})
        with self.assertRaises(LiveProcessBusy):
            self.engine.wake()
        self.assertFalse(self.engine.wake_or_defer(True, watch=True))


class ParityLaunchTests(HarnessTestCase):
    """Stage 5 Task 1c: the headless manager launch carries full configuration
    parity (option A), holds before launching with a required integration
    missing or untrusted, and pins jobs recorded before the change to the old
    suppressed launch."""

    def events(self):
        path = self.store.root / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_missing_optional_plugins_do_not_hold_new_manager_launch(self):
        spec = self.root / 'spec.md'
        spec.write_text('Create a greeting with existing tests.\n')
        self.cfg.integration_mode = 'superpowers'
        self.cfg.integration_sources = {}
        job = self.submit(spec=spec)
        self.engine.wake()
        self.assertTrue(self.providers.managers())
        self.assertNotEqual(self.store.get(job['id'])['status'], 'paused_config')

    def test_new_jobs_launch_with_parity_and_record_the_profile_hash(self):
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        managers = self.providers.managers()
        self.assertTrue(managers)
        self.assertTrue(all(call["parity"] is True for call in managers), managers)
        self.assertTrue(all(call["mcp_servers"] == () for call in managers))  # empty temp host config
        self.assertEqual(job["manager_profile_version"], manager_profile.PROFILE_VERSION)
        recorded = job["manager_profile"]
        self.assertEqual(set(recorded), {"version", "sha256"})
        self.assertEqual(recorded["version"], manager_profile.PROFILE_VERSION)
        self.assertRegex(recorded["sha256"], r"^[0-9a-f]{64}$")
        # The hash is the resolved profile of the host that answered.
        host = job["answered_by"]["provider"]
        resolved = manager_profile.profile_hash(manager_profile.resolve_profile(
            self.cfg, host=host, mode="headless", folder=Path(job["folder"])))
        self.assertEqual(recorded["sha256"], resolved)
        self.assertTrue(any(event["kind"] == "manager_profile_resolved" for event in self.events()))

    def test_parity_launch_admits_the_configured_claude_mcp_servers(self):
        mcp = {"mcpServers": {"github": {"type": "stdio", "command": "npx", "args": []}}}
        (Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json").write_text(json.dumps(mcp))
        spec = {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}
        job = self.finish(self.submit(supervisor=spec, failover=None))
        self.assertEqual(job["status"], "completed")
        managers = [call for call in self.providers.managers() if call["provider"] == "claude"]
        self.assertTrue(managers)
        self.assertTrue(all(call["parity"] is True for call in managers))
        self.assertTrue(all(call["mcp_servers"] == ("github",) for call in managers))

    def test_old_jobs_keep_their_pinned_launch(self):
        job = self.submit()
        # A job recorded before Task 1c carries no profile version.
        job.pop("manager_profile_version")
        self.store.save(job)
        job = self.finish(self.store.get(job["id"]))
        self.assertEqual(job["status"], "completed")
        managers = self.providers.managers()
        self.assertTrue(managers)
        self.assertTrue(all(call["parity"] is False for call in managers), managers)
        self.assertNotIn("manager_profile", job)
        self.assertFalse(any(event["kind"] == "manager_profile_resolved" for event in self.events()))

    def test_profile_hash_persists_before_the_launch_not_after(self):
        # The job record itself must carry the resolved profile hash the
        # moment it is recorded — not only in the event log, and not via some
        # later save — so it survives a crash between resolution and any
        # subsequent bookkeeping. An interruption nothing catches (the loop's
        # handlers all save only the paths they own) proves the ordering.
        job = self.submit(supervisor={"provider": "codex", "model": "gpt-6-sol", "effort": "high"})
        self.providers.failures[("codex", "manager")] = KeyboardInterrupt("interrupted mid-launch")
        with self.assertRaises(KeyboardInterrupt):
            self.engine.wake()
        held = self.store.get(job["id"])
        self.assertIn("manager_profile", held)
        self.assertRegex(held["manager_profile"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(any(event["kind"] == "manager_profile_resolved" for event in self.events()))

    def test_untrusted_hooks_hold_manager_launch(self):
        command = hook_install.hook_command(self.root / "trypulacion-hook", "codex", "SessionStart")
        (Path(os.environ["CODEX_HOME"]) / "hooks.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}))
        second_repo = self.root / "repo2"
        second_repo.mkdir()
        git(second_repo, "init", "-q", "-b", "main")
        git(second_repo, "config", "user.name", "Test")
        git(second_repo, "config", "user.email", "test@example.invalid")
        (second_repo / "README.md").write_text("Second project\n")
        git(second_repo, "add", ".")
        git(second_repo, "commit", "-qm", "initial")
        second = self.engine.add("Create greeting", second_repo,
                                  supervisor={"provider": "codex", "model": "gpt-6-sol", "effort": "high"})
        self.providers.greetings.clear()
        self.engine.wake()
        held = self.store.get(second["id"])
        self.assertEqual(held["status"], "paused_config")
        self.assertIn("hooks", held["pause_reason"])
        self.assertIn("/hooks", held["pause_reason"])
        self.assertEqual(self.providers.managers(), [])


class ApprovalTests(HarnessTestCase):
    def setUp(self):
        super().setUp()
        ensure_user_session(self)  # installs are the user's yes, never a job's

    def test_write_outside_waits_for_the_user_then_becomes_a_grant(self):
        request = {"kind": "write_outside", "binary": "", "package": "", "path": str(self.outside),
                   "reason": "shared build cache"}
        self.providers.reviews = [review(verdict="revise", feedback="use the cache", permission_requests=[request]),
                                  review()]
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "paused_approval")
        pending = self.store.approvals(status="pending")
        self.assertEqual((pending[0]["kind"], pending[0]["payload"]), ("write_outside", {"path": str(self.outside)}))
        self.finish(job)
        self.assertEqual(self.store.get(job["id"])["status"], "paused_approval")
        self.store.decide_approval(pending[0]["id"], "approved")
        job = self.finish(job)
        self.assertEqual(job["status"], "completed")
        self.assertIn(str(self.outside), self.workers.started[-1]["grants"])
        self.assertIn(str(self.outside), self.providers.managers()[-1]["prompt"])

    def test_missing_executable_needs_the_users_yes_before_install(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        installer = bin_dir / "fake-installer"
        installer.write_text(f"#!/bin/sh\nprintf '#!/bin/sh\\n' > {bin_dir}/am-test-tool\nchmod +x {bin_dir}/am-test-tool\n")
        installer.chmod(0o755)
        self.cfg.tool_install_command = [str(installer)]
        os.environ["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
        self.addCleanup(lambda: os.environ.update(PATH=os.environ["PATH"].split(":", 1)[1]))
        self.workers.outcomes.append({"refuse": {"status": "needs_install",
                                                 "missing": [{"binary": "am-test-tool", "package": "am-pkg"}]}})
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "paused_approval")
        self.assertFalse((bin_dir / "am-test-tool").exists())
        self.store.decide_approval(self.store.approvals(status="pending")[0]["id"], "approved")
        job = self.finish(job)
        self.assertTrue((bin_dir / "am-test-tool").exists())
        self.assertEqual(job["status"], "completed")

    def test_standing_grants_and_unusable_requests_need_no_question(self):
        self.cfg.standing_grants["packages"].append("jq")
        requests = [{"kind": "install", "binary": "jq", "package": "jq", "path": "", "reason": "json"},
                    {"kind": "install", "binary": "bad;name", "package": "x", "path": "", "reason": "x"},
                    {"kind": "write_outside", "binary": "", "package": "", "path": "/", "reason": "everything"}]
        self.providers.plan = {**PLAN, "permission_requests": requests}
        job = self.submit()
        self.engine.wake()
        decided = {a["payload"].get("binary") or a["payload"].get("path"): a["status"] for a in self.store.approvals()}
        self.assertEqual(decided, {"jq": "approved", "bad;name": "denied", "/": "denied"})
        self.assertEqual(self.store.approvals(status="pending"), [])
        self.assertNotEqual(self.store.get(job["id"])["status"], "paused_approval")

    def test_notify_command_hears_about_waiting_jobs(self):
        record = self.root / "notified.txt"
        notifier = self.root / "notify"
        notifier.write_text(f"#!/bin/sh\necho \"$@\" >> {record}\n")
        notifier.chmod(0o755)
        self.cfg.notify_command = [str(notifier)]
        self.providers.plan = {**PLAN, "permission_requests": [
            {"kind": "write_outside", "binary": "", "package": "", "path": str(self.outside), "reason": "cache"}]}
        job = self.submit()
        self.engine.wake()
        for _ in range(50):
            if record.exists():
                break
            time.sleep(0.05)
        self.assertIn(f"job {job['id']} paused_approval", record.read_text())


class ControlTests(HarnessTestCase):
    def control(self, job, action):
        self.store.set_meta(f"control_{job['id']}", action)
        self.engine.apply_controls()
        return self.store.get(job["id"])

    def test_pause_retry_cancel(self):
        job = self.submit()
        self.assertEqual(self.control(job, "pause")["status"], "paused_manual")
        self.assertEqual(self.finish(job)["status"], "paused_manual")
        self.assertEqual(self.control(job, "retry")["status"], "queued")
        self.workers.outcomes.append({"state": "running"})
        self.engine.wake()
        self.engine.wake()
        call = self.store.get(job["id"])["worker_call"]
        self.assertEqual(self.control(job, "cancel")["status"], "cancelled")
        self.assertEqual(self.workers.stopped, [call])
        self.assertIsNone(self.store.claim(self.repo))

    def test_adopt_frees_the_repository_and_release_takes_it_back(self):
        job = self.submit()
        self.assertEqual(self.store.claim(self.repo), job["id"])
        self.assertEqual(self.control(job, "adopt")["status"], "adopted")
        self.assertIsNone(self.store.claim(self.repo))
        self.assertEqual(self.finish(job)["status"], "adopted")
        self.assertEqual(self.control(job, "release")["status"], "queued")
        self.assertEqual(self.store.claim(self.repo), job["id"])
        self.assertEqual(self.finish(job)["status"], "completed")

    def test_switch_changes_the_supervisor(self):
        job = self.submit()
        spec = {"provider": "codex", "model": "gpt-6-sol", "effort": "xhigh"}
        job = self.control(job, {"action": "switch", "supervisor": spec})
        self.assertEqual(job["supervisor"], spec)
        self.assertIsNone(job["failover"])  # it was codex too
        self.finish(job)
        self.assertEqual({(c["provider"], c["effort"]) for c in self.providers.managers()}, {("codex", "xhigh")})


class CliHarnessTestCase(HarnessTestCase):
    """The shared CLI fixture: a home profile with one paused job and one
    pending approval. A base without tests of its own, exactly like
    HarnessTestCase, so each concrete test class (CliTests, DocsCliTests)
    runs its tests exactly once."""

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            def open_store(root):
                store = Store(root)
                stack.callback(store.db.close)
                return store

            stack.enter_context(mock.patch.object(cli, "Store", side_effect=open_store))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            try:
                cli.main(["--home", str(self.home), *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def setUp(self):
        super().setUp()
        ensure_user_session(self)  # approvals are the user's yes, never a job's
        self.home = self.root / "home"
        self.home.mkdir()
        Config().save(self.home / "config.json")
        self.cli_store = Store(self.home / ".runtime")
        self.job = {"id": "abc123abc123", "objective": "x", "folder": str(self.repo), "repository": str(self.repo),
                    "status": "paused_approval", "phase": "worker", "stage_index": 0, "stages": [STAGE],
                    "supervisor": Config().supervisor, "failover": Config().failover, "pinned": False}
        self.cli_store.save(self.job)
        self.cli_store.set_claim(self.repo, self.job["id"])
        self.request = self.cli_store.add_approval(self.job["id"], "install", {"binary": "jq", "package": "jq"}, "json")

    def tearDown(self):
        self.cli_store.db.close()
        super().tearDown()


class CliTests(CliHarnessTestCase):
    def test_status_and_approvals(self):
        code, out = self.run_cli("status")
        status = json.loads(out)
        self.assertEqual(status["jobs"][0]["supervisor"], "claude/claude-opus-5-5@xhigh")
        self.assertEqual(status["pending_approvals"][0]["id"], self.request)
        self.assertEqual(json.loads(self.run_cli("approvals")[1])[0]["payload"], {"binary": "jq", "package": "jq"})

    def test_approve_remember_writes_a_standing_grant(self):
        self.assertEqual(self.run_cli("approve", self.request, "--remember")[0], 0)
        self.assertEqual(self.cli_store.approvals()[0]["status"], "approved")
        self.assertEqual(Config.load(self.home / "config.json").standing_grants["packages"], ["jq"])

    def test_only_the_user_decides(self):
        os.environ["AGENT_MANAGER_JOB"] = "some-call"
        try:
            self.assertEqual(self.run_cli("approve", self.request)[0], 1)
        finally:
            os.environ.pop("AGENT_MANAGER_JOB")
        self.assertEqual(self.cli_store.approvals()[0]["status"], "pending")

    def test_controls_apply_at_once_without_a_runner(self):
        code, out = self.run_cli("adopt", self.job["id"])
        self.assertIn("adopt applied", out)
        self.assertEqual(self.cli_store.get(self.job["id"])["status"], "adopted")
        self.assertIsNone(self.cli_store.claim(self.repo))


class DocsCliTests(CliHarnessTestCase):
    """Item 2: the `docs` command group creates and commits the project's
    working documents without touching the code repository."""

    def test_docs_init_creates_the_folder_through_the_cli(self):
        code, out = self.run_cli("docs", "init", "--folder", str(self.repo))
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["path"], str(self.repo / ".docs"))
        self.assertEqual(result["created"], ["plans", "specs", "debug", "reports", "reviews", "handoff"])
        self.assertTrue(result["repository_initialised"])

    def test_docs_init_from_inside_the_folder(self):
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            code, out = self.run_cli("docs", "init")
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["repository_initialised"])
        self.assertTrue((self.repo / ".docs" / "handoff").is_dir())

    def test_docs_commit_commits_with_the_job_id(self):
        self.run_cli("docs", "init", "--folder", str(self.repo))
        docs = self.repo / ".docs"
        (docs / "reports" / "r.md").write_text("report\n")
        code, out = self.run_cli("docs", "commit", "--folder", str(self.repo), "--job", "abc123abc123")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["committed"])
        self.assertIn("abc123abc123", git(docs, "log", "-1", "--format=%s"))

    def test_docs_commit_is_a_quiet_no_op_without_a_docs_folder(self):
        code, out = self.run_cli("docs", "commit", "--folder", str(self.repo))
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["committed"])
        self.assertFalse((self.repo / ".docs").exists())


class DocsCommitTests(HarnessTestCase):
    """Item 2: a finished headless job commits the project's working
    documents; a failing commit is only an event."""

    def seed_docs(self):
        # The real worker excludes .docs before its first snapshot
        # (worker.start calls exclude_drafts first); the fake used here does
        # not, so the fixture mirrors that production order.
        from agent_harness.folder import Folder
        Folder(self.repo).exclude_drafts()
        from agent_harness.docs import init_docs
        init_docs(self.repo)
        docs = self.repo / ".docs"
        (docs / "plans" / "note.md").write_text("plan\n")
        return docs

    def events(self, kind):
        return self.store.db.execute("SELECT data FROM events WHERE kind=?", (kind,)).fetchall()

    def test_job_completion_commits_the_documents_with_the_job_id(self):
        self.seed_docs()
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertIn(job["id"], git(self.repo / ".docs", "log", "-1", "--format=%s"))
        self.assertIn("plans/note.md", git(self.repo / ".docs", "ls-files"))
        self.assertTrue(self.events("docs_committed"))

    def test_a_failing_docs_commit_never_fails_or_reopens_the_job(self):
        self.seed_docs()
        (self.repo / ".docs" / ".git" / "HEAD").write_text("garbage\n")
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertTrue(self.events("docs_commit_failed"))


class DocsContractTests(unittest.TestCase):
    """Item 2: both roles are told where working documents belong."""

    def test_the_contract_names_the_docs_folder_and_the_six_types(self):
        from agent_harness import contract
        for role, text in (("manager", contract.MANAGER), ("worker", contract.FOLDER_WORKER)):
            with self.subTest(role=role):
                self.assertIn(".docs/<type>/", text)
                for type_name in ("plans", "specs", "debug", "reports", "reviews", "handoff"):
                    self.assertIn(type_name, text)
                self.assertIn("tracked docs/", text)
                self.assertIn("call scratch", text)


class IntermediateContractTests(unittest.TestCase):
    """Item 3 (NEXT_UPDATE_PLAN): both roles are told where files that are
    not deliverables belong, and the shared report schema carries the
    optional `intermediate` field."""

    def test_the_worker_contract_names_the_intermediate_field(self):
        from agent_harness import contract
        for text in (contract.FOLDER_WORKER, contract.MANAGER):
            with self.subTest(text=text[:20]):
                self.assertIn("intermediate", text)
                self.assertIn(".docs/<type>/", text)
                self.assertIn("scratch", text)

    def test_the_role_report_schema_carries_the_optional_field(self):
        from agent_harness import contract
        for role in ("implement", "task_review"):
            schema = contract.role_report_schema(role)
            with self.subTest(role=role):
                self.assertIn("intermediate", schema["properties"])
                self.assertIn("intermediate", schema.get("optional", ()))
                self.assertNotIn("intermediate", schema["required"])


class CleanupCliTests(CliHarnessTestCase):
    """Item 3: the top-level `cleanup` command, wired to the same runtime
    every worker command uses."""

    def setUp(self):
        super().setUp()
        Config(scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")

    def record(self, call_id, intermediate=()):
        folder = Folder(self.repo)
        base = folder.snapshot(f"{REF_PREFIX}/{call_id}/base", f"{call_id} base",
                               Path(self.root / "scratch") / call_id)
        report = {"report_version": "2", "role": "implement", "summary": "done",
                  "complete": True, "status": "done", "questions": [], "risks": "none",
                  "checks": [{"command": "true", "passed": True, "evidence": "ok"}]}
        if intermediate:
            report["intermediate"] = [{"path": path, "purpose": f"intermediate {path}"}
                                      for path in intermediate]
        call_dir = self.cli_store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(folder.path), "stage": {"title": "cleanup me"},
             "created_at": time.time(), "base": base}))
        (call_dir / "status.json").write_text(json.dumps(
            {"state": "finished", "created_at": time.time(), "report": json.dumps(report)}))

    def test_an_unknown_id_refuses_with_no_json_output(self):
        code, out = self.run_cli("cleanup", "1234567890ab")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")

    def test_cleanup_removes_declared_files_through_the_cli(self):
        self.record("aaaaaaaaaaaa")
        (self.repo / "build.log").write_text("log\n")
        self.record("bbbbbbbbbbbb", intermediate=["build.log"])
        code, out = self.run_cli("cleanup", "aaaaaaaaaaaa", "bbbbbbbbbbbb")
        self.assertEqual(code, 0)
        result = json.loads(out)
        for key in ("deleted", "undeclared", "skipped", "scratch_removed", "pre_cleanup_ref"):
            self.assertIn(key, result)
        self.assertEqual(result["deleted"], ["build.log"])
        self.assertFalse((self.repo / "build.log").exists())


class AdapterTests(unittest.TestCase):
    def test_quota_requires_all_exhausted_windows(self):
        raw = {"rateLimits": {"primary": {"resetsAt": 200, "usedPercent": 100}, "secondary": {"resetsAt": 500, "usedPercent": 100}}}
        self.assertEqual(quota_window(raw, "codex", 100), (500, 500))

    def test_quota_bucket_selection(self):
        raw = {"rateLimitsByLimitId": {"codex": {"primary": {"resetsAt": 200, "usedPercent": 0}}, "other": {"primary": {"resetsAt": 800, "usedPercent": 100}}}}
        self.assertEqual(quota_window(raw, "codex", 100), (200, None))

    def test_error_classification(self):
        for message in ("You've hit your limit", '{"code":"usage_limit_reached","resets_at":1900000000}', "rate_limit_error"):
            self.assertTrue(error_from(message).exhausted)
        self.assertFalse(error_from("Invalid model or authentication failure").exhausted)
        self.assertEqual(error_from('{"resets_at":1900000000}').reset_at, 1900000000)
        for message in ('{"type": "error", "message": "Selected model is at capacity. Please try a different model."}',
                        '{"type":"overloaded_error","message":"Overloaded"}', "HTTP 529"):
            self.assertTrue(error_from(message).transient)
            self.assertFalse(error_from(message).exhausted)
        codex_offline = ('[{"type": "error", "message": "Reconnecting... 2/5 (workspace routing discovery failed)"}, '
                         '{"type": "turn.failed", "error": {"message": "workspace routing discovery failed"}}]'
                         "ERROR codex_models_manager::manager: failed to refresh available models: "
                         "Connection failed: error sending request")
        self.assertTrue(error_from(codex_offline).transient)
        self.assertFalse(error_from("Invalid model or authentication failure").transient)

    def test_strict_decisions(self):
        with self.assertRaises(ValueError):
            validate({**PLAN, "shell": "touch bad"}, PLAN_SCHEMA)
        for field, value in (("effort", "max"), ("worker_model", "glm-5.3-flash")):
            wrong = json.loads(json.dumps(PLAN))
            wrong["stages"][0][field] = value
            with self.assertRaises(ValueError):
                validate(wrong, PLAN_SCHEMA)
        for field, value in (("worker_tools", ["read", "powershell"]),
                             ("required_tools", [{"binary": f"b{i}", "package": f"p{i}"} for i in range(9)]),
                             ("worker_runtime", "codex")):
            wrong = json.loads(json.dumps(PLAN))
            wrong["stages"][0][field] = value
            with self.assertRaises(ValueError):
                validate(wrong, PLAN_SCHEMA)
        # Structured-output schemas require every property: a fresh decision
        # stage without worker_runtime is refused (legacy plans are accepted
        # separately by load_plan, not by the decision schema).
        missing = json.loads(json.dumps(PLAN))
        del missing["stages"][0]["worker_runtime"]
        with self.assertRaises(ValueError):
            validate(missing, PLAN_SCHEMA)
        with self.assertRaises(ValueError):
            validate(review(verdict="merge"), REVIEW_SCHEMA)
        with self.assertRaises(ValueError):
            validate(review(permission_requests=[{"kind": "sudo", "binary": "", "package": "", "path": "",
                                                  "reason": ""}]), REVIEW_SCHEMA)
        self.assertEqual(validate(review(), REVIEW_SCHEMA)["verdict"], "approve")

    def test_plans_from_sessions_are_normalised(self):
        stages = load_plan([{"title": "a", "task": "b", "acceptance": "c", "required_tools": ["jq", "rg:ripgrep"]}],
                           ["read"])
        self.assertEqual(stages[0]["worker_tools"], ["read"])
        self.assertEqual(stages[0]["required_tools"], [{"binary": "jq", "package": "jq"},
                                                       {"binary": "rg", "package": "ripgrep"}])
        # A legacy supplied plan predates worker_runtime: it validates against
        # a temporary "pi" placeholder and is saved WITHOUT the property, so
        # dispatch keeps the profile default for it.
        self.assertNotIn("worker_runtime", stages[0])
        with self.assertRaises(ValueError):
            load_plan({"stages": []}, ["read"])

    def test_supplied_plans_pin_or_default_the_worker_runtime(self):
        pinned = load_plan([{**STAGE, "title": "jcode stage", "worker_runtime": "jcode"}], TOOLS)
        self.assertEqual(pinned[0]["worker_runtime"], "jcode")
        legacy = load_plan([{k: v for k, v in STAGE.items() if k != "worker_runtime"}], TOOLS)
        self.assertNotIn("worker_runtime", legacy[0])
        for bad in ("codex", "", 1, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                load_plan([{**STAGE, "worker_runtime": bad}], TOOLS)
        integrated = load_plan([{**STAGE, "role": "implement", "skills": [], "checks": ["true"]}],
                               TOOLS, integrated=True)
        self.assertEqual(integrated[0]["worker_runtime"], "pi")
        # The integrated (V2) branch accepts legacy stages the same way.
        v2_legacy = load_plan([{**{k: v for k, v in STAGE.items() if k != "worker_runtime"},
                                "role": "implement", "skills": [], "checks": []}], TOOLS)
        self.assertNotIn("worker_runtime", v2_legacy[0])


class ConfigTests(unittest.TestCase):
    def save(self, **fields):
        path = Path(tempfile.mkdtemp()) / "config.json"
        path.write_text(json.dumps({**json.loads(json.dumps(Config().__dict__)), **fields}))
        return path

    def test_supervisors_and_worker_are_the_users_choice(self):
        cfg = Config.load(self.save(supervisor={"provider": "codex", "model": "anything-new", "effort": "minimal"},
                                    failover={"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"}))
        self.assertEqual(cfg.supervisor["model"], "anything-new")
        self.assertIsNone(Config.load(self.save(failover=None)).failover)
        for bad in ({"failover": {"provider": "claude", "model": "x", "effort": "y"}},
                    {"supervisor": {"provider": "gemini", "model": "x", "effort": "y"}},
                    {"supervisor": {"provider": "claude", "model": "two words", "effort": "y"}},
                    {"worker_effort": "extreme"}, {"worker_model": "two words"},
                    {"wake_probe_provider": "claude"}, {"profile": "gpt_6_manager"},
                    {"standing_grants": {"packages": "jq"}}):
            with self.assertRaises(ValueError, msg=str(bad)):
                Config.load(self.save(**bad))

    def test_supervisor_on_the_command_line(self):
        self.assertEqual(parse_supervisor("codex:gpt-6-sol:high"),
                         {"provider": "codex", "model": "gpt-6-sol", "effort": "high"})
        with self.assertRaises(ValueError):
            parse_supervisor("codex:gpt-6-sol")
        cfg = Config()
        self.assertEqual(cli.chosen_supervisor(cfg, "codex", None, "medium"),
                         {"provider": "codex", "model": "gpt-6-sol", "effort": "medium"})
        self.assertIsNone(cli.chosen_supervisor(cfg, None, None, None))

    def test_manager_cache_refresh_seconds(self):
        # Item 1 (NEXT_UPDATE_PLAN): the Claude manager's background wait ends
        # before its 1-hour prompt cache expires. Default 3480; null keeps the
        # plain 7200 s wait; anything else non-integer or under 60 is a
        # configuration error naming the key. There is deliberately no upper
        # bound: a refresh longer than the call deadline is harmless (the wait
        # simply ends with the call), so a shorter call_timeout_seconds never
        # invalidates the default.
        self.assertEqual(Config.load(self.save()).manager_cache_refresh_seconds, 3480)
        self.assertIsNone(Config.load(self.save(manager_cache_refresh_seconds=None))
                          .manager_cache_refresh_seconds)
        for good in (60, 1800, 3480, 7200, 7201):
            with self.subTest(good=good):
                self.assertEqual(
                    Config.load(self.save(manager_cache_refresh_seconds=good))
                    .manager_cache_refresh_seconds, good)
        for bad in (59, 0, -1, 3.5, "3480", True):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "manager_cache_refresh_seconds"):
                    Config.load(self.save(manager_cache_refresh_seconds=bad))
        # A profile with a call deadline below the default keeps it: the key
        # is absent, so the 3480 default stands (review 6a63b776c8ec).
        self.assertEqual(
            Config.load(self.save(call_timeout_seconds=1800))
            .manager_cache_refresh_seconds, 3480)
        self.assertEqual(
            Config.load(self.save(call_timeout_seconds=1800,
                                  manager_cache_refresh_seconds=7200))
            .manager_cache_refresh_seconds, 7200)


class StoreTests(unittest.TestCase):
    def test_event_export_recovers_partial_line_and_one_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            store.event("a")
            with (store.root / "events.jsonl").open("ab") as out:
                out.write(b'{"id": 99, "partial')
            store.event("b")
            kinds = [json.loads(line)["kind"] for line in (store.root / "events.jsonl").read_text().splitlines()]
            self.assertEqual(kinds, ["a", "b"])
            with store.lock():
                other = Store(Path(tmp))
                with self.assertRaisesRegex(RuntimeError, "Another manager"):
                    with other.lock():
                        pass
                other.db.close()
            store.db.close()


if __name__ == "__main__":
    unittest.main()
