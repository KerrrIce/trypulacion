"""Item 8a golden tests: today's exact Pi, jcode, Claude and Codex launches,
parsed answers and sandbox/permission profiles, frozen before any
launch/parsing code moves behind the runtime adapters
(``agent_harness/runtimes/``).

These are characterization tests of the CURRENT behaviour: they must pass on
the unchanged code, and must keep passing byte for byte after the move —
recorded calls (old ``call.json``/``status.json``), prompts, argv, environment
and sandbox profiles stay the same. The frozen cases are the 8a-1 set (the
Pi worker start and resume, the Pi reviewer, the jcode worker start and
resume and the report repair launch) and the 8a-2 set (the Claude and Codex
manager launches with their confinement profiles, the manager tool preflight,
the Claude usage greeting, ``invoke``'s provider-specific parsing and
``CLIProviders.quota('codex')``). Everything runs in-process (scripted
``Popen`` stand-ins, argv builders and fake CLIs); no nested ``sandbox-exec``
is applied, so nothing here needs the outer host.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import jcode_ndjson as jnd
from unittest import mock

from agent_harness import providers as providers_module
from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.contract import PLAN_SCHEMA
from agent_harness.folder import Folder
from agent_harness.jcode import parse_jcode, prepare_jcode_home
from agent_harness.providers import CLIProviders, ProviderError
from agent_harness.sandbox import Boundary, host_private_paths
from agent_harness.store import Store
from agent_harness.worker import REPAIR_PROMPT_MARKER, WorkerCalls
from test_jcode_worker import FAKE_KEY, JcodeCallTestCase
from test_report_recovery import (AnswerProcess, DeadProcess, RepairTestCase, ScriptedPi,
                                   malformed_text, pi_events, report_text)
from test_worker import STAGE

#: The discovery-suppression flags the zai worker command applies itself; a
#: version-2 manifest's worker_flags never repeat them. The golden argv is
#: built with this TEST-side copy, so a change to the production exclusion set
#: (or to where the flags are filtered) fails here.
GOLDEN_PI_FLAG_EXCLUSIONS = ("--no-extensions", "--no-skills", "--no-prompt-templates",
                             "--no-themes", "--no-context-files", "--no-approve")

SANDBOX_PREFIX = ["/usr/bin/sandbox-exec", "-f"]


def review_report_text():
    """A valid version-2 task_review report, as a scripted reviewer answers."""
    report = {"report_version": "2", "role": "task_review", "summary": "reviewed",
              "complete": True, "status": "done", "questions": [], "risks": "none",
              "checks": [{"command": "echo ok", "passed": True, "evidence": "ok"}],
              "spec_verdict": "pass", "quality_verdict": "pass",
              "reviewed_base": "b" * 40, "reviewed_head": "h" * 40, "findings": []}
    return json.dumps(report)


def jcode_run_stream(text, sid="sess-f1"):
    """One successful jcode ndjson run whose final assistant turn is `text`."""
    return "\n".join([json.dumps({"type": "start", "session_id": sid,
                                   "provider": "zai-harness", "model": "glm-5.3-flash"}),
                      json.dumps({"type": "text_delta", "text": text}),
                      json.dumps({"type": "message_end", "stop_reason": "stop"}),
                      json.dumps({"type": "done", "text": text, "session_id": sid,
                                  "provider": "zai-harness", "model": "glm-5.3-flash"})]) + "\n"


class GoldenScriptedPi(ScriptedPi):
    """ScriptedPi that also records each launch's environment and cwd, and
    answers jcode runs: a `--ndjson` launch gets a jcode-shaped ndjson stream
    instead of Pi's final event."""

    def __init__(self, pi_runs=(), jcode_runs=()):
        super().__init__(pi_runs)
        self.jcode_runs = list(jcode_runs)
        self.environments, self.cwd = [], None

    def __call__(self, cmd, **kwargs):
        if cmd[0] == worker_module.SANDBOX_EXEC:  # a worker launch, not the runner
            self.environments.append(dict(kwargs.get("env") or {}))
            self.cwd = kwargs.get("cwd")
            if "--ndjson" in cmd:
                self.launches.append(list(cmd))
                return AnswerProcess(self.jcode_runs.pop(0))
        return super().__call__(cmd, **kwargs)


class PiWorkerGoldenTests(RepairTestCase):
    """The Pi worker's exact start and resume launches, environment, profile,
    prompt and parsed answer (in-process; the scripted CLI stands in for Pi)."""

    def scripted(self, *runs):
        self.pi = GoldenScriptedPi(runs)
        import unittest.mock as mock
        from agent_harness import worker as worker_module
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=self.pi)
        patcher.start()
        self.addCleanup(patcher.stop)
        return self.pi

    def test_fresh_worker_launch_is_exact(self):
        self.scripted({"text": report_text()})
        call_id = self.start_call()
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        _, spec, _ = self.workers.read(call_id)
        scratch = self.workers.scratch(call_id)
        profile = self.workers.calls / call_id / "sandbox.sb"
        # worker_flags are data from the recorded manifest; only the
        # discovery-suppression flags are folded into the base argv, filtered
        # with the test-side exclusion tuple above.
        flags = [flag for flag in spec["integrations"]["worker_flags"]
                 if flag not in GOLDEN_PI_FLAG_EXCLUSIONS]
        expected = [*SANDBOX_PREFIX, str(profile), self.cfg.pi_bin,
                    "--provider", "zai", "--model", "glm-5.3", "--thinking", "max",
                    "--mode", "json", "--print",
                    "--session-dir", str(scratch / "session"),
                    "--no-skills", "--no-prompt-templates", "--no-themes",
                    "--no-context-files", "--no-approve",
                    "--tools", "read,write,bash,remember,recall,mcp",
                    *flags]
        self.assertEqual(self.pi.launches, [expected])
        self.assertEqual(status["command"], expected)
        # The environment that matters: the call id, the isolated TMPDIR, the
        # git ceiling, the guard-first PATH and the role/integration markers.
        env = self.pi.environments[0]
        self.assertEqual(env["AGENT_MANAGER_JOB"], call_id)
        self.assertEqual(env["TMPDIR"], f"{scratch}/")
        self.assertEqual(env["GIT_CEILING_DIRECTORIES"], str(self.workers.scratch_root))
        self.assertEqual(env["PATH"].split(":")[0], str(scratch / "bin"))
        self.assertEqual(env["AGENT_MANAGER_ROLE"], "implement")
        self.assertEqual(env["JITI_FS_CACHE"], "false")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(env["PI_MEMORY_DIR"], str(self.memory))
        self.assertNotIn("JCODE_HOME", env)
        self.assertEqual(self.pi.cwd, str(self.repo))
        # The sandbox profile's write boundary: the repository, the scratch,
        # the memory store and Pi's own agent dir; .git/hooks and .git/config
        # stay protected.
        text = profile.read_text()
        self.assertIn(f'(subpath "{self.repo}")', text)
        self.assertIn(f'(subpath "{scratch}")', text)
        self.assertIn(f'(subpath "{self.memory}")', text)
        self.assertIn(f'(subpath "{Path.home() / ".pi"}")', text)
        self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', text)
        self.assertIn(f'(literal "{self.repo / ".git" / "config"}")', text)
        # The prompt: the role instruction, the assignment data block and the
        # role report contract, never the jcode tool note.
        prompt = (self.workers.calls / call_id / "prompt.txt").read_text()
        self.assertIn("ASSIGNMENT DATA:", prompt)
        self.assertIn('"granted_tools": ["read", "write", "bash", "remember", "recall", "mcp"]', prompt)
        self.assertIn("Read and follow each assigned skill before acting:", prompt)
        self.assertIn("Return exactly one JSON object matching this role report schema:", prompt)
        self.assertNotIn("Worker runtime: jcode", prompt)
        # The parsed answer: exactly the scripted final assistant text.
        self.assertEqual((self.workers.calls / call_id / "response.txt").read_text(), report_text())

    def test_resumed_worker_launch_is_exact(self):
        self.scripted({"text": report_text()}, {"text": report_text(complete=False,
                                                                    status="needs_context",
                                                                    questions=["Which greeting?"])})
        first = self.start_call()
        finished = self.run_call(first)
        self.assertEqual(finished["state"], "finished", finished.get("failure"))
        session = self.workers.session_file(first)
        resumed = self.workers.resume(first, "please finish it")
        self.assertEqual(resumed["status"], "started", resumed)
        second = resumed["call_id"]
        status = self.run_call(second)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        _, spec, _ = self.workers.read(second)
        scratch = self.workers.scratch(second)
        flags = [flag for flag in spec["integrations"]["worker_flags"]
                 if flag not in GOLDEN_PI_FLAG_EXCLUSIONS]
        expected = [*SANDBOX_PREFIX, str(self.workers.calls / second / "sandbox.sb"),
                    self.cfg.pi_bin,
                    "--provider", "zai", "--model", "glm-5.3", "--thinking", "max",
                    "--mode", "json", "--print",
                    "--fork", str(session), "--session-dir", str(scratch / "session"),
                    "--no-skills", "--no-prompt-templates", "--no-themes",
                    "--no-context-files", "--no-approve",
                    "--tools", "read,write,bash,remember,recall,mcp",
                    *flags]
        self.assertEqual(self.pi.launches[1], expected)
        self.assertEqual(status["command"], expected)
        self.assertEqual(spec["resume"]["from"], first)
        self.assertEqual(spec["resume"]["session"], str(session))
        # The resumed prompt carries the manager's note and the WORKER_RESUME
        # shape, never fresh assignment instructions alone.
        prompt = (self.workers.calls / second / "prompt.txt").read_text()
        self.assertIn("Your previous run of this stage ended", prompt)
        self.assertIn("Your manager says: please finish it", prompt)
        self.assertIn("Current assignment:", prompt)
        self.assertEqual((self.workers.calls / second / "response.txt").read_text(),
                         report_text(complete=False, status="needs_context",
                                     questions=["Which greeting?"]))

    def test_pi_answer_golden(self):
        # One enclosing ```json fence is normalized away; extra prose blocks
        # are preserved for the supervisor to interpret.
        fenced = pi_events("```json\n{\"complete\": true}\n```")
        self.assertEqual(CLIProviders.pi_answer(fenced, "", 0, "glm-5.3"), '{"complete": true}')
        mixed = pi_events("first block\n```json\n{\"a\": 1}\n```\nlast words")
        # Only one enclosing fence around the WHOLE answer is normalized; a
        # fence inside surrounding prose is kept for the supervisor.
        self.assertEqual(CLIProviders.pi_answer(mixed, "", 0, "glm-5.3"),
                         'first block\n```json\n{"a": 1}\n```\nlast words')
        # Pi stopped before its final agent_end: transient, exact message.
        with self.assertRaises(ProviderError) as stopped:
            CLIProviders.pi_answer('{"type": "message_update"}\n', "boom", 0, "glm-5.3")
        self.assertTrue(stopped.exception.transient)
        self.assertEqual(str(stopped.exception),
                         "Pi stopped before its final agent_end (exit code 0): boom")
        # A quota exhaustion with Z.ai's reset sentence: exhausted with the
        # reset epoch in the profile's zone.
        body = ('{"error": {"code": "1310", "message": "Weekly/Monthly Limit Exhausted. '
                'Your limit will reset at 2026-11-01 00:00:00"}}')
        with self.assertRaises(ProviderError) as drained:
            CLIProviders.pi_answer(pi_events(error=body), "", 1, "glm-5.3",
                                   timezone="Asia/Shanghai")
        self.assertTrue(drained.exception.exhausted)
        import datetime
        from zoneinfo import ZoneInfo
        self.assertEqual(datetime.datetime.fromtimestamp(
            drained.exception.reset_at, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
            "2026-11-01 00:00:00")
        # A different provider/model than requested never answers.
        wrong = json.dumps({"type": "agent_end", "willRetry": False, "messages": [
            {"role": "assistant", "provider": "zai", "model": "glm-4.7", "stopReason": "stop",
             "content": [{"type": "text", "text": "hi"}]}]}) + "\n"
        with self.assertRaises(ProviderError) as swapped:
            CLIProviders.pi_answer(wrong, "", 0, "glm-5.3")
        self.assertEqual(str(swapped.exception),
                         "Pi returned a different provider/model than requested")


class PiReviewerGoldenTests(RepairTestCase):
    """The Pi reviewer launch: discovery off, the explicit leaves and the
    reviewer's reduced write boundary."""

    def reviewer_spec(self):
        manifest = self.workers.integrations.prepare(
            self.repo, self.repo, "task_review", [], ["read", "grep", "find", "ls"],
            [self.repo, self.memory], runtime="pi")
        call_id = "r" * 12
        call_dir = self.workers.calls / call_id
        call_dir.mkdir(parents=True)
        spec = {"call_id": call_id, "folder": str(self.repo), "repository": str(self.repo),
                "cwd": str(self.repo), "stage": {**STAGE, "role": "task_review"},
                "tools": manifest["tools"], "requires": [],
                "writable_paths": [str(self.memory)], "model": "glm-5.3", "effort": "max",
                "base": "deadbeef", "created_at": 0.0, "resume": None,
                "worker_runtime": "pi", "integrations": manifest}
        return spec, call_dir, manifest

    def test_reviewer_launch_is_exact(self):
        spec, call_dir, manifest = self.reviewer_spec()
        scratch = self.workers.scratch(spec["call_id"])
        command = self.workers.command(spec, call_dir,
                                       ["--session-dir", str(scratch / "session")])
        flags = [flag for flag in manifest["worker_flags"]
                 if flag not in GOLDEN_PI_FLAG_EXCLUSIONS]
        expected = [*SANDBOX_PREFIX, str(call_dir / "sandbox.sb"), self.cfg.pi_bin,
                    "--provider", "zai", "--model", "glm-5.3", "--thinking", "max",
                    "--mode", "json", "--print",
                    "--session-dir", str(scratch / "session"),
                    # A fresh reviewer's manifest pins discovery off: the
                    # --no-extensions flag rides in worker_flags (not the
                    # base command's own flags) and survives the fold.
                    "--no-skills", "--no-prompt-templates", "--no-themes",
                    "--no-context-files", "--no-approve", "--no-extensions",
                    "--tools", "read,grep,find,ls,remember,recall",
                    *flags]
        self.assertEqual(command, expected)
        text = (call_dir / "sandbox.sb").read_text()
        # The reviewer's reduced boundary: no repository root, only the
        # scratch, the memory store and Pi's own agent dir.
        self.assertNotIn(f'(subpath "{self.repo}")', text)
        self.assertIn(f'(subpath "{scratch}")', text)
        self.assertIn(f'(subpath "{self.memory}")', text)
        self.assertIn(f'(subpath "{Path.home() / ".pi"}")', text)
        self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', text)

    def test_pinned_pre_change_reviewer_manifest_keeps_its_argv(self):
        # A review call recorded before the discovery policy carries no
        # extension_discovery field: its --no-extensions never appears.
        spec, call_dir, manifest = self.reviewer_spec()
        manifest.pop("extension_discovery")
        spec["integrations"] = manifest
        command = self.workers.command(spec, call_dir, ["--session-dir", "sessions"])
        self.assertNotIn("--no-extensions", command)

    def test_reviewer_prompt_names_the_write_boundary(self):
        # The real prompt assembly (WorkerCalls.execute), not a local literal:
        # a Pi reviewer is told exactly the adapter's write-boundary sentence.
        spec, call_dir, _ = self.reviewer_spec()
        self.scripted({"text": review_report_text()})
        answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(answer, review_report_text())
        prompt = (call_dir / "prompt.txt").read_text()
        self.assertIn("You are an independent reviewer in a read-only exported source snapshot.", prompt)
        self.assertIn("Only your memory store and scratch are writable.", prompt)
        self.assertNotIn("Only your scratch is writable.", prompt)
        self.assertIn('"role": "task_review"', prompt)


class JcodeWorkerGoldenTests(JcodeCallTestCase):
    """The jcode worker's exact start and resume launches, isolated
    environment and reduced sandbox profile."""

    def setUp(self):
        super().setUp()
        # No detached runner: the launch under test is built in-process via
        # command()/jcode_env(), so the runner Popen is scripted dead.
        runner = ScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_start_launch_is_exact(self):
        started = self.workers.start(self.repo, STAGE, tools=["read", "write"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        call_id = started["call_id"]
        _, spec, _ = self.workers.read(call_id)
        self.assertEqual(spec["worker_runtime"], "jcode")
        self.assertEqual(spec["model"], "glm-5.3-flash")
        self.assertEqual(spec["effort"], "max")
        call_dir = self.workers.calls / call_id
        command = self.workers.command(spec, call_dir, None)
        self.assertEqual(command,
                         [*SANDBOX_PREFIX, str(call_dir / "sandbox.sb"),
                          str(self.fake), "run", "--ndjson", "--no-update", "-C", str(self.repo),
                          "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                          "--tools", "read,write"])
        text = (call_dir / "sandbox.sb").read_text()
        self.assertIn(f'(subpath "{self.repo}")', text)
        self.assertIn(f'(subpath "{self.workers.scratch(call_id)}")', text)
        self.assertNotIn(f'(subpath "{Path.home() / ".pi"}")', text)
        self.assertNotIn(f'(subpath "{Path.home() / ".jcode"}")', text)
        self.assertIn(f'(literal "{self.repo / ".git" / "config"}")', text)

    def test_resume_launch_is_exact(self):
        started = self.workers.start(self.repo, STAGE, tools=["read"], runtime="jcode")
        call_id = started["call_id"]
        _, spec, _ = self.workers.read(call_id)
        call_dir = self.workers.calls / call_id
        command = self.workers.command(spec, call_dir, "sess-f1")
        self.assertEqual(command,
                         [*SANDBOX_PREFIX, str(call_dir / "sandbox.sb"),
                          str(self.fake), "run", "--ndjson", "--no-update", "-C", str(self.repo),
                          "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                          "--tools", "read", "--resume", "sess-f1"])

    def test_launch_environment_is_exact(self):
        started = self.workers.start(self.repo, STAGE, tools=["read"], runtime="jcode")
        _, spec, _ = self.workers.read(started["call_id"])
        scratch = self.workers.scratch(started["call_id"])
        env = self.workers.jcode_env(spec, {"PATH": "/usr/bin:/bin", "JCODE_GATEWAY_ENABLED": "1",
                                            "PI_MEMORY_DIR": "/nowhere"})
        self.assertEqual(env, {
            "PATH": "/usr/bin:/bin",
            "JCODE_HOME": str(scratch / "jcode-home"),
            "JCODE_RUNTIME_DIR": str(scratch / "jcode-runtime"),
            "TMPDIR": str(scratch / "tmp"),
            "HOME": str(scratch / "home"),
            "XDG_CONFIG_HOME": str(scratch / "xdg"),
            "XDG_CACHE_HOME": str(scratch / "home/.cache"),
            "XDG_DATA_HOME": str(scratch / "home/.local/share"),
            "CODEX_HOME": str(scratch / "codex"),
            "CLAUDE_CONFIG_DIR": str(scratch / "claude"),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "HARNESS_ZAI_KEY": FAKE_KEY,
            "JCODE_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1", "JCODE_NO_AUTO_UPDATE": "1",
            "JCODE_HOOKS_DISABLED": "1", "JCODE_NON_INTERACTIVE": "1", "JCODE_MEMORY_ENABLED": "0",
            "JCODE_SWARM_ENABLED": "0", "JCODE_NO_BROWSER": "1", "JCODE_GATEWAY_ENABLED": "0",
            "JCODE_AMBIENT_ENABLED": "0", "JCODE_DISABLE_CLAUDE_MCP": "1"})

    def test_jcode_answer_golden(self):
        # The measured multi-tool run: the answer is the last assistant turn's
        # text, byte for byte.
        self.assertEqual(CLIProviders.jcode_answer(jnd.P01_BASELINE, "", 0), "created hello.txt")
        # The measured torn stream (stop_reason null, exit 0) is a transient
        # interruption, and its partial text never becomes the answer.
        with self.assertRaises(ProviderError) as incomplete:
            CLIProviders.jcode_answer(jnd.P15_TORN, "", 0)
        self.assertTrue(incomplete.exception.transient)
        self.assertIn("stop_reason is None", str(incomplete.exception))
        # A SIGTERM-truncated stream (no final message_end at all) is transient too.
        with self.assertRaises(ProviderError) as killed:
            CLIProviders.jcode_answer(jnd.P16_SIGTERM, "", -15)
        self.assertTrue(killed.exception.transient)
        # A pinned-identity violation never answers, whatever the exit code.
        impostor = jnd.variant(jnd.P01_BASELINE, start={"model": "glm-4.7"})
        with self.assertRaises(ProviderError) as swapped:
            CLIProviders.jcode_answer(impostor, "", 0)
        self.assertIn("the pinned worker is zai-harness/glm-5.3-flash", str(swapped.exception))
    def test_reviewer_prompt_names_the_write_boundary(self):
        # The real prompt assembly (WorkerCalls.execute) for a jcode reviewer:
        # its own write-boundary sentence and tool note, never Pi's.
        import hashlib
        bundle = self.store.root / "integration-bundles" / "golden-reviewer"
        bundle.mkdir(parents=True)
        (bundle / "harness-mapping.md").write_text("mapping\n")
        manifest = {"bundle": str(bundle),
                    "hashes": {"harness-mapping.md": hashlib.sha256(b"mapping\n").hexdigest()},
                    "executables": [], "role": "task_review", "version": 2,
                    "memory_dir": str(self.memory), "skills": [], "skill_paths": [],
                    "environment": {}, "tools": ["read", "grep", "find", "ls"],
                    "worker_flags": []}
        call_id = "r" * 12
        settings = parse_jcode(self.cfg.jcode)
        home, digest = prepare_jcode_home(self.workers.scratch(call_id), settings)
        spec = {"call_id": call_id, "folder": str(self.repo), "repository": str(self.repo),
                "cwd": str(self.repo), "stage": {**STAGE, "role": "task_review"},
                "tools": manifest["tools"], "requires": [],
                "writable_paths": [str(self.memory)], "worker_runtime": "jcode",
                "model": "glm-5.3-flash", "effort": "max", "base": "deadbeef",
                "created_at": 0.0, "resume": None,
                "jcode": {"bin": str(self.fake), "version": "0.99.1",
                          "home": str(home), "config_hash": digest, "settings": settings},
                "integrations": manifest}
        call_dir = self.workers.calls / call_id
        call_dir.mkdir(parents=True)
        scripted = GoldenScriptedPi(jcode_runs=[jcode_run_stream(review_report_text())])
        with mock.patch.object(worker_module.subprocess, "Popen", side_effect=scripted):
            answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(answer, review_report_text())
        prompt = (call_dir / "prompt.txt").read_text()
        self.assertIn("You are an independent reviewer in a read-only exported source snapshot.", prompt)
        self.assertIn("Only your scratch is writable.", prompt)
        self.assertNotIn("Only your memory store and scratch are writable.", prompt)
        self.assertIn("Worker runtime: jcode, model glm-5.3-flash at max effort.", prompt)
        self.assertIn('"role": "task_review"', prompt)


class ReportRepairGoldenTests(RepairTestCase):
    """The report repair launch: the same conversation, read-only tools and a
    boundary without the repository."""

    def test_repair_launch_is_exact(self):
        self.scripted({"text": malformed_text()}, {"text": report_text()})
        call_id = self.start_call()
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        repair = status["report_repair"]
        self.assertTrue(repair["succeeded"])
        call_dir = self.workers.calls / call_id
        _, spec, _ = self.workers.read(call_id)
        flags = [flag for flag in spec["integrations"]["worker_flags"]
                 if flag not in GOLDEN_PI_FLAG_EXCLUSIONS]
        expected = [*SANDBOX_PREFIX, str(call_dir / "report-repair.sb"), self.cfg.pi_bin,
                    "--provider", "zai", "--model", "glm-5.3", "--thinking", "max",
                    "--mode", "json", "--print",
                    "--session", repair["session"],
                    "--no-skills", "--no-prompt-templates", "--no-themes",
                    "--no-context-files", "--no-approve",
                    "--tools", "read,remember,recall",
                    *flags]
        self.assertEqual(status["repair_command"], expected)
        self.assertEqual(self.pi.launches[1], expected)
        self.assertNotIn("--session-dir", status["repair_command"])
        text = (call_dir / "report-repair.sb").read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', text)
        self.assertIn(f'(subpath "{self.workers.scratch(call_id)}")', text)
        self.assertIn(f'(subpath "{self.memory}")', text)
        self.assertIn(f'(subpath "{Path.home() / ".pi"}")', text)
        prompt = (call_dir / "report-repair-prompt.txt").read_text()
        self.assertIn(REPAIR_PROMPT_MARKER, prompt)
        self.assertIn("report-format repair only", prompt)
        self.assertIn("report_version", prompt)
        # The repair's answer is parsed by the same strict reader.
        self.assertEqual((call_dir / "response.txt").read_text(), report_text())
        self.assertEqual((call_dir / "report-attempt-1.txt").read_text(), report_text())


# -- Item 8a-2: the Claude and Codex manager runtimes ------------------------
#
# Everything below freezes today's exact supervisor launches and output
# parsing (stage 8a-2 of .docs/specs/next-update-item8a-runtime-adapters.md):
# the same characterization rules as the 8a-1 classes above. The launches run
# through argv builders, a scripted Popen (the Claude manager would wrap a
# real sandbox-exec, which cannot nest here) and fake codex binaries — never a
# model call, never the outer host.

#: codex-cli 0.166.0's observed feature surface (the same measured table the
#: provider suite's fake serves).
CODEX_FEATURES = (("code_mode_host", "stable", "true"),
                  ("shell_tool", "stable", "true"),
                  ("unified_exec", "stable", "true"),
                  ("multi_agent", "stable", "true"),
                  ("code_mode", "under development", "false"))

#: The exact -c/--disable probe argv of the preflight's sandbox-mode policy
#: probe (manager_surface_overrides()): frozen literally, PROBE table and all.
GOLDEN_SURFACE_OVERRIDES = [
    "-c", 'approval_policy="never"', "-c", 'default_permissions="agent_manager"',
    "-c", 'permissions.agent_manager.filesystem={":root"="read", ":workspace_roots"='
          '{"."="write", ".git"="write", ".git/hooks"="read", ".git/config"="read"}}',
    "-c", "permissions.agent_manager.network.enabled=true",
    "--disable", "multi_agent", "--disable", "multi_agent_v2",
    "--disable", "browser_use", "--disable", "computer_use",
    "--disable", "in_app_browser", "--disable", "image_generation",
    "--disable", "artifact", "--disable", "goals", "--disable", "view_image",
    "--disable", "code_mode",
    "-c", "features.shell_tool=true", "-c", "features.unified_exec=true",
    "-c", "features.code_mode_host=true", "-c", 'web_search="disabled"']


class ScriptedRun:
    """One scripted supervisor run under a patched Popen: its scripted stdout
    is written to the redirected log file (invoke re-reads it from disk), the
    --output-last-message file gets the scripted answer, stdin absorbs the
    prompt, and the process is already dead so no signal is ever sent."""

    returncode, pid = 0, 424242

    def __init__(self, text, answer):
        self._text, self._answer = text, answer
        self.stdin = io.StringIO()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def communicate(self, prompt, timeout=None):
        return "", ""


class ScriptedSupervisor:
    """Popen stand-in for supervisor launches (the Claude manager under its
    Seatbelt prefix): records each launch's argv, environment and cwd, plays
    the scripted stream into the redirected stdout log and the codex
    --output-last-message file, and passes everything else to the real Popen
    (captured at import time — the scripted tests patch subprocess.Popen
    itself, and providers.subprocess IS that module, so re-reading the
    attribute at call time would re-enter the mock and recurse forever)."""

    def __init__(self, text="", answer=""):
        self.text, self.answer = text, answer
        self.launches, self.environments, self.cwd = [], [], None

    def __call__(self, cmd, **kwargs):
        if cmd[:1] != [worker_module.SANDBOX_EXEC] and cmd[:2] != ["codex", "exec"] \
                and cmd[:1] != ["claude"]:
            return REAL_POPEN(cmd, **kwargs)
        self.launches.append(list(cmd))
        self.environments.append(dict(kwargs.get("env") or {}))
        self.cwd = kwargs.get("cwd")
        if kwargs.get("stdout") is not None:
            kwargs["stdout"].write(self.text)
            kwargs["stdout"].flush()
        if "--output-last-message" in cmd:
            Path(cmd[cmd.index("--output-last-message") + 1]).write_text(self.answer)
        return ScriptedRun(self.text, self.answer)


#: The real Popen, captured at import time for ScriptedSupervisor's
#: fallback (see there for why re-reading the attribute under the patch
#: would recurse).
REAL_POPEN = subprocess.Popen


class ManagerGoldenTestCase(unittest.TestCase):
    """A store, config, boundary and fake CLIs for the supervisor goldens.

    Every test runs hermetically: the environment is a fixed minimal one (no
    ORCA_*/CLAUDE*/CODEX_* host variables, a HOME inside this test's tree), so
    the frozen argv, profiles and probe traffic are identical on any machine
    — the Orca deny entries in the Codex permission profile derive from
    ORCA_* variables and the default HOME's Application Support folder
    (sandbox.py), and the host may set both. Paths are real paths from the
    start: the host's temp dir can sit behind a symlink (/var/folders →
    /private/var/...), and Seatbelt and the permission profile resolve paths
    before writing them in."""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        home = self.root / "home"
        home.mkdir()
        patcher = mock.patch.dict(os.environ,
                                  {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                   "HOME": str(home)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = Store(self.root / "runtime")
        self.cfg = Config()
        self.provider = CLIProviders(self.cfg, self.store)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.approved = self.root / "approved"
        self.boundary = Boundary(self.root, self.scratch, [self.approved],
                                 [self.root / ".git" / "hooks"], [self.root / ".git" / "config"],
                                 job="job1", scratch_root=self.scratch)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def executable(self, body, name="fake_cli"):
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\n" + body)
        path.chmod(0o700)
        self.cfg.claude_bin = self.cfg.codex_bin = str(path)
        return path

    def codex_cli(self, features=None, exec_body=""):
        """The fake codex binary the provider suite measured: --version,
        features list (effective state) and debug prompt-input (the policy
        rendering) served offline, any other argv a model launch running
        exec_body; every invocation appends argv, CODEX_HOME and cwd to a log."""
        table = {name: [stage, state] for name, stage, state in
                 (features if features is not None else CODEX_FEATURES)}
        log = self.root / "codex-invocations.jsonl"
        path = self.root / "fake-codex"
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            f"with open({str(log)!r}, 'a') as handle:\n"
            "    handle.write(json.dumps({'argv': args, 'CODEX_HOME': os.environ.get('CODEX_HOME'),"
            " 'cwd': os.getcwd()}) + '\\n')\n"
            "if args == ['--version']:\n"
            "    print('codex-cli 0.166.0')\n"
            "elif args[:2] == ['debug', 'prompt-input']:\n"
            "    overrides = {args[i + 1].split('=', 1)[0]: args[i + 1].split('=', 1)[1]"
            "                for i, flag in enumerate(args) if flag == '-c' and '=' in args[i + 1]}\n"
            "    mode = 'workspace-write'\n"
            "    home = os.environ.get('CODEX_HOME')\n"
            "    if home:\n"
            "        try:\n"
            "            with open(os.path.join(home, 'config.toml'), 'rb') as file:\n"
            "                import tomllib\n"
            "                mode = tomllib.load(file).get('sandbox_mode', mode)\n"
            "        except (OSError, ValueError):\n"
            "            pass\n"
            "    if 'sandbox_mode' in overrides:\n"
            "        mode = overrides['sandbox_mode'].strip(chr(34))\n"
            "    elif 'default_permissions' in overrides:\n"
            "        mode = 'workspace-write'\n"
            "    print(json.dumps([{'type': 'environment', "
            "                       'text': '`sandbox_mode` is `' + mode + '`: (rendered policy)'}]))\n"
            "elif args[:2] == ['features', 'list']:\n"
            f"    features = {table!r}\n"
            "    for i, flag in enumerate(args):\n"
            "        if flag in ('--disable', '--enable') and args[i + 1] in features:\n"
            "            features[args[i + 1]][1] = 'true' if flag == '--enable' else 'false'\n"
            "    for name, (stage, state) in features.items():\n"
            "        print(f'{name} {stage} {state}')\n"
            "else:\n" + (textwrap.indent(exec_body, "    ") or "    pass\n"))
        path.chmod(0o700)
        self.cfg.codex_bin = str(path)
        return path

    def codex_invocations(self):
        return [json.loads(line) for line in
                (self.root / "codex-invocations.jsonl").read_text().splitlines()]

    def filesystem_rule(self, real):
        """The exact boundary-derived filesystem table the codex launch pins
        (the host-private "none" tail exists only where Orca is installed)."""
        hooks, config = real / ".git" / "hooks", real / ".git" / "config"
        frozen = ('{":root"="read", ":workspace_roots"={"."="write", ".git"="write", '
                  '".git/hooks"="read", ".git/config"="read"}, '
                  f'"{real / "scratch"}"="write", "{real / "approved"}"="write", '
                  f'"{hooks}"="read", "{config}"="read"}}')
        tail = ", ".join(f'"{path}"="none"' for path in host_private_paths())
        return frozen + (f", {tail}" if tail else "")


class ClaudeManagerGoldenTests(ManagerGoldenTestCase):
    """The Claude supervisor's exact manager launch (argv, Seatbelt profile,
    environment), its pinned pre-parity variant and its usage greeting."""

    def test_manager_launch_is_exact(self):
        sb = self.root / "sb.sb"
        expected = ["/usr/bin/sandbox-exec", "-f", str(sb), "claude", "--print",
                    "--model", "claude-opus-5-5", "--effort", "xhigh",
                    "--output-format", "stream-json", "--verbose",
                    "--no-session-persistence", "--restricted",
                    "--tools", "Read,Edit,Write,Glob,Grep,Bash",
                    "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                    "--settings", '{"sandbox": {"enabled": false}, '
                                  '"permissions": {"allow": ["Bash"]}}',
                    "--add-dir", str(self.scratch), "--add-dir", str(self.approved)]
        self.assertEqual(
            self.provider.manager_command("claude", "claude-opus-5-5", "xhigh", self.boundary,
                                          self.root / "out", None, sb), expected)
        # A schema rides as --json-schema with the file's exact text.
        schema = self.root / "schema.json"
        schema.write_text('{"type":"object"}')
        with_schema = self.provider.manager_command(
            "claude", "claude-opus-5-5", "xhigh", self.boundary, self.root / "out", schema, sb)
        self.assertEqual(with_schema, [*expected, "--json-schema", '{"type":"object"}'])
        # Configured MCP servers widen exactly the settings' allow list.
        with_mcp = self.provider.manager_command(
            "claude", "claude-opus-5-5", "xhigh", self.boundary, self.root / "out", None, sb,
            mcp_servers=("zureka", "github", "bad name!"))
        expected[expected.index("--settings") + 1] = (
            '{"sandbox": {"enabled": false}, '
            '"permissions": {"allow": ["Bash", "mcp__github__*", "mcp__zureka__*"]}}')
        self.assertEqual(with_mcp, expected)

    def test_pinned_manager_launch_is_exact(self):
        # Jobs recorded before the parity change keep the fully suppressed
        # launch they were pinned to, byte for byte.
        sb = self.root / "sb.sb"
        expected = ["/usr/bin/sandbox-exec", "-f", str(sb), "claude", "--print",
                    "--model", "claude-opus-5-5", "--effort", "xhigh",
                    "--output-format", "stream-json", "--verbose",
                    "--no-session-persistence", "--restricted",
                    "--tools", "Read,Edit,Write,Glob,Grep,Bash",
                    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                    "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                    "--settings", '{"sandbox": {"enabled": false}, '
                                  '"permissions": {"allow": ["Bash"]}}',
                    "--add-dir", str(self.scratch), "--add-dir", str(self.approved)]
        self.assertEqual(
            self.provider.manager_command("claude", "claude-opus-5-5", "xhigh", self.boundary,
                                          self.root / "out", None, sb, parity=False), expected)

    def test_manager_invoke_writes_the_seatbelt_profile_and_environment(self):
        # The full manager invoke under a scripted Popen: the profile file's
        # bytes are exactly boundary.seatbelt(), the child environment carries
        # the boundary's TMPDIR/CLAUDE_CODE_TMPDIR/AGENT_MANAGER_JOB and no
        # host markers, and the launch runs in the job folder.
        payload = {"decision": "done"}
        stream = (json.dumps({"type": "rate_limit_event",
                              "rate_limit_info": {"status": "allowed", "resetsAt": 1900000001}})
                  + "\n" + json.dumps({"type": "result", "is_error": False,
                                       "structured_output": payload, "result": ""}) + "\n")
        scripted = ScriptedSupervisor(stream)
        with mock.patch.object(providers_module.subprocess, "Popen", side_effect=scripted):
            answer = self.provider.invoke("claude", "manager", "xhigh", "inspect only",
                                          self.boundary.folder, PLAN_SCHEMA, model="claude-opus-5-5",
                                          boundary=self.boundary)
        self.assertEqual(json.loads(answer), payload)
        call = self.store.meta("last_call")
        self.assertEqual((call["provider"], call["role"]), ("claude", "manager"))
        profile = self.store.root / "calls" / call["call_id"] / "sandbox.sb"
        self.assertEqual(profile.read_text(), self.boundary.seatbelt())
        self.assertIn(f'(subpath "{self.root}")', profile.read_text())
        self.assertIn(f'(subpath "{self.root / ".git" / "hooks"}")', profile.read_text())
        env = scripted.environments[0]
        self.assertEqual(env["TMPDIR"], f"{self.scratch}/")
        self.assertEqual(env["CLAUDE_CODE_TMPDIR"], str(self.scratch))
        self.assertEqual(env["AGENT_MANAGER_JOB"], "job1")
        self.assertEqual(env["GIT_CEILING_DIRECTORIES"], str(self.scratch))
        self.assertNotIn("CLAUDECODE", env)
        self.assertEqual(Path(scripted.cwd), self.root)
        self.assertEqual(scripted.launches[0][:3], ["/usr/bin/sandbox-exec", "-f", str(profile)])
        self.assertEqual(self.store.meta("quota_claude")["reset_at"], 1900000001)

    def test_usage_greeting_is_exact(self):
        expected = ["claude", "--print", "--model", "claude-haiku-4-5-20251001",
                    "--effort", "low", "--output-format", "stream-json", "--verbose",
                    "--no-session-persistence", "--restricted", "--strict-mcp-config",
                    "--mcp-config", '{"mcpServers":{}}', "--tools", "",
                    "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                    "--system-prompt", "Reply with exactly: hello. Do not use tools."]
        self.assertEqual(
            self.provider.command("claude", "quota_probe", "low", self.root, self.root / "out",
                                  None, "claude-haiku-4-5-20251001"), expected)
        schema = self.root / "schema.json"
        schema.write_text('{"type":"object"}')
        self.assertEqual(
            self.provider.command("claude", "quota_probe", "low", self.root, self.root / "out",
                                  schema, "claude-haiku-4-5-20251001"),
            [*expected, "--json-schema", '{"type":"object"}'])

    def test_invoke_parses_the_claude_stream_and_records_quota(self):
        # The greeting launch runs the fake CLI for real (no sandbox prefix),
        # so the provider-specific parse is frozen end to end: the structured
        # answer, the recorded Claude window, the boundary denials kept for the
        # manager's next call and the recorded call files.
        reset = int(time.time()) + 500
        payload = {"answer": "done"}
        denial = {"tool_name": "Write", "tool_input": {"file_path": "/outside/x"}}
        self.executable(
            "import json, sys\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'allowed', 'resetsAt': {reset}}}}}))\n"
            f"print(json.dumps({{'type': 'result', 'is_error': False, 'structured_output': {payload!r},"
            f" 'result': '', 'permission_denials': [{denial!r}]}}))\n")
        answer = self.provider.invoke("claude", "quota_probe", "low", "Hello. Reply with exactly: hello",
                                      self.root, model="claude-haiku-4-5-20251001")
        self.assertEqual(json.loads(answer), payload)
        self.assertEqual(self.provider.last_denials, [denial])
        quota = self.store.meta("quota_claude")
        self.assertEqual((quota["reset_at"], quota["blocked_until"], quota["source"]),
                         (reset, None, "rate_limit_event"))
        call = self.store.meta("last_call")
        directory = self.store.root / "calls" / call["call_id"]
        self.assertEqual((directory / "prompt.txt").read_text(), "Hello. Reply with exactly: hello")
        self.assertEqual(json.loads((directory / "response.txt").read_text()), payload)
        self.assertIn('{"type": "result"', (directory / "stdout.log").read_text())

    def test_invoke_marks_a_rejection_drained_with_the_blocked_reset(self):
        reset = int(time.time()) + 900
        self.executable(
            "import json, sys\n"
            "sys.stdin.read()\n"
            f"print(json.dumps({{'type': 'rate_limit_event', 'rate_limit_info': {{'status': 'rejected', 'resetsAt': {reset}}}}}))\n"
            "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'temporarily unavailable'}))\n")
        with self.assertRaises(ProviderError) as caught:
            self.provider.invoke("claude", "quota_probe", "low", "hello", self.root,
                                 model="claude-haiku-4-5-20251001")
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(caught.exception.reset_at, reset)
        self.assertEqual(self.store.meta("quota_claude")["blocked_until"], reset)

    def test_invoke_refuses_unreadable_claude_json(self):
        self.executable("import sys\n"
                        "sys.stdin.read()\n"
                        'print(\'{"type": "result", "is_error": false}\')\n'
                        "print('not json')\n")
        with self.assertRaisesRegex(ProviderError, "Invalid Claude JSON"):
            self.provider.invoke("claude", "quota_probe", "low", "hello", self.root,
                                 model="claude-haiku-4-5-20251001")

    def test_record_claude_events_golden(self):
        now = time.time()
        result, rejected = self.provider.record_claude_events([{
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "allowed", "unifiedWindows": {
                "five_hour": {"utilization": .2, "resetsAt": now + 100},
                "seven_day": {"utilization": 1, "resetsAt": now + 500},
            }}}])
        self.assertFalse(rejected)
        self.assertEqual({key: value for key, value in result.items() if key != "observed_at"},
                         {"reset_at": now + 500, "blocked_until": now + 500,
                          "source": "rate_limit_event"})
        self.assertIsInstance(result["observed_at"], float)
        events = (self.store.root / "events.jsonl").read_text()
        self.assertIn('"quota_refreshed"', events)
        self.assertIn('"provider": "claude"', events)
        # A rejection with no reset window at all reports only the rejection.
        self.assertEqual(self.provider.record_claude_events([
            {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}]),
            (None, True))


class CodexManagerGoldenTests(ManagerGoldenTestCase):
    """The Codex supervisor's exact manager launch (argv and native permission
    profile), its pinned variant, its usage greeting and the metadata
    preflight's exact probe traffic."""

    def test_manager_launch_is_exact(self):
        out = self.root / "out"
        expected = ["codex", "exec", "--ephemeral", "--model", "gpt-6-sol",
                    "-c", 'model_reasoning_effort="high"',
                    "-c", 'approval_policy="never"',
                    "--cd", str(self.root),
                    "-c", 'default_permissions="agent_manager"',
                    "-c", f"permissions.agent_manager.filesystem={self.filesystem_rule(self.root)}",
                    "-c", "permissions.agent_manager.network.enabled=true",
                    "--json", "--color", "never", "--output-last-message", str(out),
                    "--disable", "multi_agent", "--disable", "multi_agent_v2",
                    "--disable", "browser_use", "--disable", "computer_use",
                    "--disable", "in_app_browser", "--disable", "image_generation",
                    "--disable", "artifact", "--disable", "goals", "--disable", "view_image",
                    "--disable", "code_mode",
                    "-c", "features.shell_tool=true", "-c", "features.unified_exec=true",
                    "-c", "features.code_mode_host=true",
                    "-c", 'web_search="disabled"', "-"]
        self.assertEqual(
            self.provider.manager_command("codex", "gpt-6-sol", "high", self.boundary, out, None, None),
            expected)
        # A schema rides as --output-schema with the path, never the text.
        schema = self.root / "schema.json"
        schema.write_text('{"type":"object"}')
        with_schema = self.provider.manager_command(
            "codex", "gpt-6-sol", "high", self.boundary, out, schema, None)
        self.assertEqual(with_schema, [*expected[:-1], "--output-schema", str(schema), "-"])

    def test_pinned_manager_launch_is_exact(self):
        out = self.root / "out"
        expected = ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
                    "--model", "gpt-6-sol",
                    "-c", 'model_reasoning_effort="high"',
                    "-c", 'approval_policy="never"',
                    "--cd", str(self.root),
                    "-c", 'default_permissions="agent_manager"',
                    "-c", f"permissions.agent_manager.filesystem={self.filesystem_rule(self.root)}",
                    "-c", "permissions.agent_manager.network.enabled=true",
                    "--json", "--color", "never", "--output-last-message", str(out),
                    "--disable", "multi_agent", "--disable", "multi_agent_v2",
                    "--disable", "apps", "--disable", "plugins", "--disable", "hooks",
                    "--disable", "browser_use", "--disable", "computer_use",
                    "--disable", "in_app_browser", "--disable", "image_generation",
                    "--disable", "code_mode", "--disable", "artifact", "--disable", "goals",
                    "--disable", "view_image", "--disable", "memories",
                    "-c", 'web_search="disabled"', "-"]
        self.assertEqual(
            self.provider.manager_command("codex", "gpt-6-sol", "high", self.boundary, out, None,
                                          None, parity=False), expected)

    def test_usage_greeting_is_exact(self):
        out = self.root / "out"
        expected = ["codex", "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
                    "--model", "gpt-5.4-mini",
                    "-c", 'model_reasoning_effort="low"',
                    "-c", 'approval_policy="never"',
                    "--sandbox", "read-only",
                    "--json", "--color", "never", "--cd", str(self.root),
                    "--output-last-message", str(out),
                    "--disable", "shell_tool", "--disable", "unified_exec",
                    "--disable", "multi_agent", "--disable", "multi_agent_v2",
                    "--disable", "apps", "--disable", "plugins", "--disable", "hooks",
                    "--disable", "browser_use", "--disable", "computer_use",
                    "--disable", "in_app_browser", "--disable", "image_generation",
                    "--disable", "code_mode", "--disable", "code_mode_host",
                    "--disable", "artifact", "--disable", "goals", "--disable", "view_image",
                    "--disable", "memories",
                    "-c", 'web_search="disabled"', "-"]
        self.assertEqual(
            self.provider.command("codex", "quota_probe", "low", self.root, out, None, "gpt-5.4-mini"),
            expected)

    def test_manager_tool_preflight_probe_traffic_is_exact(self):
        self.codex_cli()
        self.assertEqual(
            self.provider.manager_tool_preflight("codex"),
            {"ready": True, "version": "0.166.0", "execution_backend": "code_mode_host",
             "reason": ""})
        seen = self.codex_invocations()
        self.assertEqual(
            [record["argv"] for record in seen],
            [["--version"],
             ["features", "list", *[flag for feature in
                                     ("multi_agent", "multi_agent_v2", "browser_use", "computer_use",
                                      "in_app_browser", "image_generation", "artifact", "goals",
                                      "view_image", "code_mode")
                                     for flag in ("--disable", feature)]],
             ["debug", "prompt-input", *GOLDEN_SURFACE_OVERRIDES]])
        # The probes run isolated: their CODEX_HOME and cwd sit under the
        # controller store, and the hostile config the policy probe plants is
        # cleaned up with the scratch.
        for record in seen:
            home = Path(record["CODEX_HOME"])
            self.assertTrue(home.is_relative_to(self.store.root), record)
            self.assertTrue(Path(record["cwd"]).is_relative_to(self.store.root), record)
            self.assertFalse(home.parent.exists(), record)

    def test_manager_invoke_launch_and_output_parse_are_exact(self):
        # The full manager invoke against the fake codex CLI (its native
        # permission profile needs no sandbox-exec, so it runs anywhere): the
        # model launch's argv is exactly the golden manager command, the answer
        # is the --output-last-message file, and a failed turn never answers.
        self.codex_cli(exec_body=textwrap.dedent("""
            import sys
            from pathlib import Path
            sys.stdin.read()
            path = Path(sys.argv[sys.argv.index('--output-last-message') + 1])
            path.write_text('{"ok": true}')
            print(json.dumps({"type": "turn.completed"}))
            """))
        answer = self.provider.invoke("codex", "manager", "high", "inspect", self.boundary.folder,
                                      model="gpt-6-sol", boundary=self.boundary)
        self.assertEqual(json.loads(answer), {"ok": True})
        launch = self.codex_invocations()[-1]["argv"]
        self.assertEqual(
            launch,
            ["exec", "--ephemeral", "--model", "gpt-6-sol",
             "-c", 'model_reasoning_effort="high"',
             "-c", 'approval_policy="never"',
             "--cd", str(self.root),
             "-c", 'default_permissions="agent_manager"',
             "-c", f"permissions.agent_manager.filesystem={self.filesystem_rule(self.root)}",
             "-c", "permissions.agent_manager.network.enabled=true",
             "--json", "--color", "never",
             "--output-last-message", str(self.store.root / "calls" /
                                          self.store.meta("last_call")["call_id"] / "response.txt"),
             "--disable", "multi_agent", "--disable", "multi_agent_v2",
             "--disable", "browser_use", "--disable", "computer_use",
             "--disable", "in_app_browser", "--disable", "image_generation",
             "--disable", "artifact", "--disable", "goals", "--disable", "view_image",
             "--disable", "code_mode",
             "-c", "features.shell_tool=true", "-c", "features.unified_exec=true",
             "-c", "features.code_mode_host=true",
             "-c", 'web_search="disabled"', "-"])
        self.assertEqual(self.provider.last_denials, [])

        self.codex_cli(exec_body="import json, sys\n"
                      "sys.stdin.read()\n"
                      "print(json.dumps({'type': 'turn.failed',"
                      " 'error': {'message': 'usage_limit_reached'}}))\n")
        with self.assertRaises(ProviderError) as failed:
            self.provider.invoke("codex", "manager", "high", "work", self.boundary.folder,
                                 model="gpt-6-sol", boundary=self.boundary)
        self.assertTrue(failed.exception.exhausted)

    def test_greeting_that_uses_a_work_tool_is_refused(self):
        self.executable("import json, sys\n"
                        "from pathlib import Path\n"
                        "sys.stdin.read()\n"
                        "Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('done')\n"
                        "print(json.dumps({'type': 'item.completed',"
                        " 'item': {'type': 'command_execution', 'command': 'touch bad'}}))\n")
        with self.assertRaisesRegex(ProviderError, "usage greeting used a work tool"):
            self.provider.invoke("codex", "quota_probe", "low", "hello", self.root,
                                 model="gpt-5.4-mini")

    def test_quota_json_rpc_traffic_is_exact(self):
        record = self.root / "app-server-stdin.jsonl"
        self.executable(
            "import json, sys\n"
            f"log = open({str(record)!r}, 'a')\n"
            "for line in sys.stdin:\n"
            "    log.write(line)\n"
            "    log.flush()\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('method') == 'initialize':\n"
            "        print(json.dumps({'id': 'srv-1', 'method': 'server/ping'}), flush=True)\n"
            "        print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)\n"
            "    elif msg.get('method') == 'account/rateLimits/read':\n"
            "        print(json.dumps({'id': msg['id'], 'result': {'rateLimits': "
            "{'primary': {'resetsAt': 1900000000, 'usedPercent': 4}}}}), flush=True)\n")
        result = self.provider.quota("codex")
        self.assertEqual(result, {"rateLimits": {"primary": {"resetsAt": 1900000000,
                                                            "usedPercent": 4}}})
        self.assertEqual(
            record.read_text().splitlines(),
            ['{"id": 1, "method": "initialize", "params": '
             '{"clientInfo": {"name": "agent-manager", "version": "0.7.1"}}}',
             '{"id": "srv-1", "error": {"code": -32601, "message": "Read-only quota client"}}',
             '{"method": "initialized", "params": {}}',
             '{"id": 2, "method": "account/rateLimits/read", "params": {}}'])


# -- Item 4a-1: the Codex worker runtime -------------------------------------
#
# The worker role joins the manager adapter (runtimes/codex.py): a
# natively-confined `codex exec` worker launch, its Codex JSON event stream
# and codex_answer. Everything runs against the scripted fake CLI in
# tests/fixtures/fake_codex_worker.py (a plain script — the Codex runtime is
# natively confined, so its launches need no sandbox-exec and run anywhere),
# hermetically like the classes above.

#: The fake worker CLI's fixed session id (its thread.started report).
CODEX_FAKE_SESSION = "th_fake_0123456789abcdef"

#: A valid legacy worker report as the fake answers with.
CODEX_FAKE_REPORT = {"summary": "codex greeting", "complete": True, "risks": "none",
                     "checks": [{"command": "write greeting", "passed": True,
                                 "evidence": "hello"}]}


def codex_worker_stream(text, session=CODEX_FAKE_SESSION, usage=None):
    """One successful codex worker run whose final agent message is `text`."""
    return "".join(json.dumps(event) + "\n" for event in (
        {"type": "thread.started", "thread_id": session},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "item_0", "type": "command_execution",
                                               "command": "printf hello", "aggregated_output": "hello\n",
                                               "exit_code": 0, "status": "completed"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message",
                                               "text": text}},
        {"type": "turn.completed",
         "usage": usage if usage is not None else {"input_tokens": 40, "output_tokens": 20}}))


class CodexWorkerGoldenTests(ManagerGoldenTestCase):
    """The Codex worker's exact launches (argv, native permission table,
    environment, profile artifact), its event/answer parsing and its typed
    errors — item 4a-1 of .docs/specs/next-update-item4-codex-fallback-worker.md."""

    def setUp(self):
        super().setUp()
        # A real (empty) repository the call works in, the fake worker CLI
        # from the fixtures, and a stored passing boundary probe so start()'s
        # gate opens (the probe itself has its own suite in
        # test_runtime_adapters).
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.repo, check=True)
        self.fake = self.root / "bin" / "codex"
        self.fake.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_codex_worker.py", self.fake)
        self.fake.chmod(0o700)
        self.cfg.codex_bin = str(self.fake)
        self.cfg.scratch_dir = str(self.root / "scratch")
        # A transient failure retries after a delay; the torn-stream test
        # exercises that path, so no real waiting happens here.
        self.cfg.worker_resume_delays = []
        self.cfg.roles = {"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                     "effort": "high"}}
        self.store.set_meta("codex_worker_probe",
                            {"ok": True, "version": "0.166.0", "checked_at": 0.0})
        self.workers = WorkerCalls(self.cfg, self.store, self.root / "home")
        # The detached runner is scripted dead: the launches under test are
        # built and run in-process (the codex exec launch itself runs the
        # fake CLI for real — it needs no sandbox-exec wrapper).
        runner = ScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.workers.store.db.close()
        self.temp.cleanup()

    def codex_worker_rule(self, repo, scratch, grants=()):
        """The exact native permission table the worker launch pins (the
        test-side spelling of the boundary: workspace write with .git hooks
        and config read, the scratch and grants writable, the protected
        paths and the harness runtime read-only)."""
        hooks, files = Folder(repo).protected()
        package = Path(worker_module.__file__).resolve().parent.parent
        protected = [*hooks, self.store.root,
                     *(path.resolve() for path in package.glob("*/.runtime"))]
        entries = [('":root"', '"read"'),
                   ('":workspace_roots"', '{"."="write", ".git"="write", '
                    '".git/hooks"="read", ".git/config"="read"}')]
        entries += [(f'"{Path(p).resolve()}"', '"write"') for p in (scratch, *grants)]
        entries += [(f'"{Path(p).resolve()}"', '"read"') for p in (*protected, *files)]
        entries += [(f'"{p}"', '"none"') for p in host_private_paths()]
        return "{" + ", ".join(f"{key}={value}" for key, value in entries) + "}"

    def disable_flags(self):
        return [flag for feature in ("multi_agent", "multi_agent_v2", "apps", "plugins",
                                     "hooks", "browser_use", "computer_use", "in_app_browser",
                                     "image_generation", "code_mode", "artifact", "goals",
                                     "view_image", "memories")
                for flag in ("--disable", feature)]

    def start_codex_call(self, **options):
        started = self.workers.start(self.repo, STAGE, **options)
        self.assertEqual(started["status"], "started", started)
        return started["call_id"]

    def test_worker_launch_is_exact(self):
        call_id = self.start_codex_call(tools=["read", "write"], runtime="codex")
        _, spec, _ = self.workers.read(call_id)
        self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                         ("codex", "gpt-terra-6.1", "high"))
        scratch = self.workers.scratch(call_id)
        expected = [str(self.fake), "exec", "--ignore-user-config", "--ignore-rules",
                    "--model", "gpt-terra-6.1",
                    "-c", 'model_reasoning_effort="high"',
                    "-c", 'approval_policy="never"',
                    "--cd", str(self.repo),
                    "-c", 'default_permissions="agent_manager"',
                    "-c", "permissions.agent_manager.filesystem="
                          + self.codex_worker_rule(self.repo, scratch),
                    "-c", "permissions.agent_manager.network.enabled=true",
                    "--json", "--color", "never",
                    *self.disable_flags(),
                    "-c", 'web_search="disabled"', "-"]
        self.assertEqual(self.workers.command(spec, self.workers.calls / call_id, None), expected)
        # The seatbelt profile is still written (the stage checks and the
        # record keep it): the same write boundary, .git protected.
        text = (self.workers.calls / call_id / "sandbox.sb").read_text()
        self.assertIn(f'(subpath "{self.repo}")', text)
        self.assertIn(f'(subpath "{scratch}")', text)
        self.assertIn(f'(literal "{self.repo / ".git" / "config"}")', text)

    def test_resumed_worker_launch_is_exact(self):
        call_id = self.start_codex_call(tools=["read"])
        _, spec, _ = self.workers.read(call_id)
        command = self.workers.command(spec, self.workers.calls / call_id, CODEX_FAKE_SESSION)
        # The real `exec resume` refuses --cd/--color after it (codex 0.166).
        self.assertEqual(command[:8], [str(self.fake), "exec", "--cd", str(self.repo), "--color",
                                       "never", "resume", CODEX_FAKE_SESSION])
        self.assertNotIn("--ephemeral", command)  # the session must persist
        self.assertEqual(command[-1], "-")

    def test_report_repair_launch_pins_the_narrow_table(self):
        call_id = self.start_codex_call(tools=["read", "write"])
        _, spec, _ = self.workers.read(call_id)
        scratch = self.workers.scratch(call_id)
        repair = self.workers.command(spec, self.workers.calls / call_id,
                                      CODEX_FAKE_SESSION, report_only=True)
        table = next(element for element in repair
                     if element.startswith("permissions.agent_manager.filesystem=")) \
            .partition("filesystem=")[2]
        self.assertIn(f'"{scratch.resolve()}"="write"', table)
        self.assertNotIn('"."="write"', table)  # no workspace write on a repair
        # The wide launch keeps the workspace write; the repair table is
        # pinned beside it in the spec.
        self.assertEqual(spec["codex"]["filesystem"], self.codex_worker_rule(self.repo, scratch))
        self.assertEqual(spec["codex"]["repair_filesystem"], table)

    def test_execute_runs_the_cli_hermetically_and_parses_the_answer(self):
        call_id = self.start_codex_call(tools=["read", "write"])
        call_dir, spec, _ = self.workers.read(call_id)
        answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["summary"], "codex greeting")
        self.assertEqual((call_dir / "response.txt").read_text(), answer)
        # The session id the stream reported is the call's recorded session
        # (the resume token), and the pump kept the token usage.
        self.assertEqual(self.workers.status(call_id)["session"], CODEX_FAKE_SESSION)
        activity = json.loads((call_dir / "activity.json").read_text())
        self.assertEqual(activity["usage"], {"input_tokens": 40, "cached_input_tokens": 0,
                                            "output_tokens": 20})
        seen = json.loads((self.workers.scratch(call_id) / "seen.json").read_text())
        self.assertEqual(seen["cwd"], str(self.repo))
        self.assertIn("ASSIGNMENT DATA:", seen["prompt"])
        env = seen["env"]
        self.assertEqual(env["AGENT_MANAGER_JOB"], call_id)
        self.assertEqual(env["TMPDIR"], f"{self.workers.scratch(call_id)}/")
        self.assertTrue(env["PATH"].startswith(f"{self.workers.scratch(call_id)}/bin:"))

    def test_drained_run_is_typed_and_recorded_on_the_codex_account(self):
        call_id = self.start_codex_call(tools=["read"])
        with mock.patch.dict(os.environ, {"FAKE_CODEX_WORKER_MODE": "drained"}):
            self.workers.run(call_id)  # the runner entry, in-process
        status = self.workers.status(call_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "exhausted")
        self.assertEqual(status["failure"]["reset_at"], 1900000000.0)
        # The exhaustion belongs to the codex account, never the zai primary.
        self.assertEqual(self.store.meta("quota_codex")["reset_at"], 1900000000.0)
        self.assertIsNone(self.store.meta("quota_zai"))

    def test_torn_stream_is_transient(self):
        call_id = self.start_codex_call(tools=["read"])
        call_dir, spec, _ = self.workers.read(call_id)
        with mock.patch.dict(os.environ, {"FAKE_CODEX_WORKER_MODE": "torn"}):
            with self.assertRaises(ProviderError) as torn:
                self.workers.execute(spec, call_dir, threading.Event())
        self.assertTrue(torn.exception.transient)
        self.assertIn("turn.completed", str(torn.exception))

    def test_codex_answer_golden(self):
        # The answer is the last agent_message; one enclosing fence is
        # normalized away exactly as pi_answer/jcode_answer do.
        self.assertEqual(CLIProviders.codex_answer(
            codex_worker_stream('{"complete": true}'), "", 0), '{"complete": true}')
        self.assertEqual(CLIProviders.codex_answer(
            codex_worker_stream("```json\n{\"a\": 1}\n```"), "", 0), '{"a": 1}')
        # Two turns in one stream: only the LAST agent message answers.
        earlier = codex_worker_stream("prelude report") + codex_worker_stream(
            '{"complete": true}', session=CODEX_FAKE_SESSION + "x")
        self.assertEqual(CLIProviders.codex_answer(earlier, "", 0), '{"complete": true}')
        # A torn line before the last one never parses (the last line alone
        # may be torn mid-write, like pi/jcode).
        with self.assertRaises(ProviderError) as torn:
            CLIProviders.codex_answer('{"type": "turn.started"}\nnot json\n'
                                      '{"type": "turn.completed"}\n', "", 0)
        self.assertIn("Unreadable codex output", str(torn.exception))
        # A stream that never ended: transient, exact message.
        with self.assertRaises(ProviderError) as stopped:
            CLIProviders.codex_answer('{"type": "thread.started", "thread_id": "t"}\n',
                                      "boom", 0)
        self.assertTrue(stopped.exception.transient)
        self.assertEqual(str(stopped.exception),
                         "codex stopped before its final turn.completed (exit code 0): boom")
        # A turn failure is classified: drained with the reset epoch, and a
        # transport-flavoured error is transient.
        body = '{"message": "usage limit reached; \\"resets_at\\": 1900000000"}'
        with self.assertRaises(ProviderError) as drained:
            CLIProviders.codex_answer(
                '{"type": "turn.failed", "error": ' + body + '}\n', "", 1)
        self.assertTrue(drained.exception.exhausted)
        self.assertEqual(drained.exception.reset_at, 1900000000.0)
        with self.assertRaises(ProviderError) as transient:
            CLIProviders.codex_answer(
                json.dumps({"type": "error", "message": "stream error: connection reset"}) + "\n",
                "", 1)
        self.assertTrue(transient.exception.transient)
        # A nonzero exit that reported nothing is transient, and an empty
        # final message never answers.
        with self.assertRaises(ProviderError) as silent:
            CLIProviders.codex_answer("", "", 1)
        self.assertTrue(silent.exception.transient)
        with self.assertRaises(ProviderError) as empty:
            CLIProviders.codex_answer(codex_worker_stream(""), "", 0)
        self.assertIn("empty", str(empty.exception))

    def test_codex_stream_pump_golden(self):
        from agent_harness.runtimes.codex import copy_codex_stream
        lines = codex_worker_stream("report")
        with tempfile.TemporaryDirectory() as tmp:
            activity = Path(tmp) / "activity.json"
            sessions = []
            stream = lines + json.dumps({"type": "item.started", "item": {
                "id": "item_9", "type": "command_execution", "command": "sleep 60",
                "status": "in_progress"}}) + "\n"
            out = io.StringIO()
            copy_codex_stream(io.StringIO(stream), out, activity, sessions.append)
            self.assertEqual(out.getvalue(), stream)
            self.assertEqual(sessions, [CODEX_FAKE_SESSION])
            data = json.loads(activity.read_text())
            self.assertEqual([tool["id"] for tool in data["running"]], ["item_9"])
            self.assertEqual(data["running"][0]["tool"], "command_execution")
            self.assertEqual(data["running"][0]["target"], "sleep 60")
            self.assertEqual(data["usage"], {"input_tokens": 40, "output_tokens": 20})


# -- Item 8c-1: the Claude Code worker and reviewer runtime ---------------
#
# The worker and reviewer roles join the manager adapter (runtimes/claude.py):
# a Seatbelt-confined `claude -p --output-format stream-json --verbose` worker
# launch (the prompt on stdin, `--resume <session>` fix loops), its stream-json
# events and claude_answer. Everything runs hermetically: the launches under
# test are built in-process behind a scripted Popen stand-in (a real
# sandbox-exec cannot apply inside this sandbox), the fake CLI in
# tests/fixtures/fake_claude_worker.py serves the probe and contract suites in
# test_runtime_adapters.

#: The fake worker CLI's fixed session id (its system/init report).
CLAUDE_FAKE_SESSION = "sess-claude-fake-0123456789abcdef"

#: A valid legacy worker report as the scripted stream answers with.
CLAUDE_FAKE_REPORT = {"summary": "claude greeting", "complete": True, "risks": "none",
                      "checks": [{"command": "write greeting", "passed": True,
                                  "evidence": "hello"}]}


def claude_role_report():
    """A valid version-2 implement report, as a scripted integrated claude
    worker answers with (the integrated path validates it)."""
    report = {"report_version": "2", "role": "implement", "status": "done",
              "questions": [], "summary": "claude greeting", "complete": True,
              "risks": "none",
              "checks": [{"command": "write greeting", "passed": True,
                          "evidence": "hello"}]}
    return json.dumps(report)

#: The harness's claude worker settings payload (manager_settings, reused).
CLAUDE_WORKER_SETTINGS = '{"sandbox": {"enabled": false}, "permissions": {"allow": ["Bash"]}}'


def claude_worker_stream(text, session=CLAUDE_FAKE_SESSION, usage=None, result=None):
    """One successful claude stream-json run whose result event is `text`."""
    final = {"type": "result", "subtype": "success", "is_error": False, "result": text,
             "session_id": session,
             "usage": usage if usage is not None else
             {"input_tokens": 40, "cache_read_input_tokens": 0, "output_tokens": 20}}
    if result:
        final.update(result)
    return "".join(json.dumps(event) + "\n" for event in (
        {"type": "system", "subtype": "init", "session_id": session, "model": "claude-sonnet-5",
         "cwd": "/repo", "tools": ["Read", "Write", "Edit", "Glob", "Grep", "LS", "Bash"],
         "mcp_servers": []},
        {"type": "assistant", "session_id": session,
         "message": {"id": "msg_1", "role": "assistant", "model": "claude-sonnet-5",
                     "content": [{"type": "tool_use", "id": "toolu_1", "name": "Write",
                                  "input": {"file_path": "greeting.txt",
                                            "content": "hello\n"}}]}},
        {"type": "user", "session_id": session,
         "message": {"role": "user", "content": [{"type": "tool_result",
                                                      "tool_use_id": "toolu_1",
                                                      "content": "Write confirmed",
                                                      "is_error": False}]}},
        final))


class ClaudeAnswerProcess(AnswerProcess):
    """One scripted claude worker run: the stream-json contract on stdout,
    stdin absorbs the prompt, and the exit code is scripted (the drained
    contract exits nonzero)."""

    def __init__(self, stream, returncode=0):
        super().__init__(stream)
        self.returncode = returncode


class ClaudeScriptedPopen:
    """Popen stand-in for a claude worker launch (item 8c-1): the detached
    runner dies at once, a Seatbelt-wrapped claude launch answers from a
    scripted stream-json run, and everything else (git, the fake CLI's own
    children, ...) goes to the real Popen (captured at import time — the
    scripted tests patch subprocess.Popen itself, and the adapter's subprocess
    IS that module, so re-reading the attribute under the patch would
    recurse)."""

    def __init__(self, claude_bin, runs=()):
        self.claude_bin, self.runs = str(claude_bin), list(runs)
        self.launches, self.environments, self.cwd, self.prompts = [], [], None, []
        self.real = REAL_POPEN

    def scripted_launch(self, cmd):
        return (cmd[0] == sys.executable
                or (cmd[0] == worker_module.SANDBOX_EXEC and self.claude_bin in cmd))

    def __call__(self, cmd, **kwargs):
        if not self.scripted_launch(cmd):
            return self.real(cmd, **kwargs)
        if cmd[0] == sys.executable:  # the detached runner
            return DeadProcess()
        self.launches.append(list(cmd))
        self.environments.append(dict(kwargs.get("env") or {}))
        self.cwd = kwargs.get("cwd")
        run = self.runs.pop(0) if self.runs else {}
        stream = run.get("stream") or claude_worker_stream(run.get("text", json.dumps(CLAUDE_FAKE_REPORT)))
        return ClaudeAnswerProcess(stream, run.get("returncode", 0))


class ClaudeWorkerGoldenTests(ManagerGoldenTestCase):
    """The Claude worker's exact launches (argv, Seatbelt profile,
    environment), its reviewer variant, its event/answer parsing and its
    typed errors — item 8c-1 of .docs/specs/next-update-item8c-more-adapters.md."""

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.repo, check=True)
        self.fake = self.root / "bin" / "claude"
        self.fake.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_claude_worker.py", self.fake)
        self.fake.chmod(0o700)
        self.cfg.claude_bin = str(self.fake)
        self.cfg.scratch_dir = str(self.root / "scratch")
        self.cfg.worker_resume_delays = []
        self.cfg.roles = {"worker": {"runtime": "claude", "model": "claude-sonnet-5",
                                     "effort": "high"},
                          "reviewer": {"runtime": "claude", "model": "claude-sonnet-5",
                                       "effort": "high"}}
        self.store.set_meta("claude_worker_probe",
                            {"ok": True, "version": "2.1.318", "checked_at": 0.0})
        self.workers = WorkerCalls(self.cfg, self.store, self.root / "home")
        self.runner = ClaudeScriptedPopen(self.fake)
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.workers.store.db.close()
        self.temp.cleanup()

    def start_claude_call(self, **options):
        started = self.workers.start(self.repo, STAGE, **options)
        self.assertEqual(started["status"], "started", started)
        return started["call_id"]

    def scripted(self, *runs):
        self.runner.runs = list(runs)

    def test_worker_launch_is_exact(self):
        call_id = self.start_claude_call(
            tools=["read", "write", "edit", "grep", "find", "ls", "bash"], runtime="claude")
        _, spec, _ = self.workers.read(call_id)
        self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                         ("claude", "claude-sonnet-5", "high"))
        scratch = self.workers.scratch(call_id)
        profile = self.workers.calls / call_id / "sandbox.sb"
        expected = [*SANDBOX_PREFIX, str(profile), str(self.fake),
                    "--print", "--model", "claude-sonnet-5", "--effort", "high",
                    "--output-format", "stream-json", "--verbose", "--restricted",
                    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                    "--tools", "Read,Write,Edit,Grep,Glob,LS,Bash",
                    "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                    "--settings", CLAUDE_WORKER_SETTINGS,
                    "--add-dir", str(scratch)]
        self.assertEqual(self.workers.command(spec, self.workers.calls / call_id, None), expected)
        # The seatbelt profile: the repository, the scratch and the claude
        # config dir writable; .git/hooks and .git/config protected, and the
        # CLI's own settings and credentials read-only inside the config dir.
        text = profile.read_text()
        self.assertIn(f'(subpath "{self.repo}")', text)
        self.assertIn(f'(subpath "{scratch}")', text)
        self.assertIn(f'(subpath "{self.root / "home" / ".claude"}")', text)
        self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', text)
        self.assertIn(f'(literal "{self.repo / ".git" / "config"}")', text)
        self.assertIn(f'(literal "{self.root / "home" / ".claude" / "settings.json"}")', text)
        self.assertIn(f'(literal "{self.root / "home" / ".claude" / ".credentials.json"}")', text)
        # The full AM-013 surface (the OCR review's finding): everything the
        # user's next unsandboxed session LOADS from the config dir stays
        # read-only — agents/ (subagents), commands/ (slash commands),
        # skills/, output-styles/ and plugins/ beside settings.json,
        # settings.local.json (hooks — arbitrary shell commands on session
        # events), .credentials.json and CLAUDE.md (the global memory
        # injected into every session).
        home_claude = self.root / "home" / ".claude"
        for name in ("plugins", "agents", "commands", "skills", "output-styles"):
            self.assertIn(f'(subpath "{home_claude / name}")', text)
        for name in ("settings.local.json", "CLAUDE.md"):
            self.assertIn(f'(literal "{home_claude / name}")', text)
        # The pinned per-call state records the add-dirs the CLI's own
        # --restricted mode needs.
        self.assertEqual(spec["claude"]["add_dirs"], [str(scratch)])
        self.assertEqual(spec["claude"]["repair_add_dirs"], [str(scratch)])

    def test_the_config_dir_protections_are_the_full_am013_surface(self):
        # The AM-013 rule the state root cites, pinned exactly: a confined
        # worker with Write/Edit/Bash must not be able to plant anything the
        # user's next unsandboxed session loads or runs from the config dir
        # (the OCR review's finding: the original list was plugins/ plus two
        # files — far thinner than the Pi rule it cited).
        from agent_harness.runtimes import claude as claude_runtime
        self.assertEqual(claude_runtime.CLAUDE_PROTECTED_DIRS,
                         ("plugins", "agents", "commands", "skills", "output-styles"))
        self.assertEqual(claude_runtime.CLAUDE_PROTECTED_FILES,
                         ("settings.json", "settings.local.json", ".credentials.json",
                          "CLAUDE.md"))

    def test_resumed_worker_launch_is_exact(self):
        first = self.start_claude_call(tools=["read", "write"], runtime="claude")
        self.scripted({"text": json.dumps(CLAUDE_FAKE_REPORT)})
        self.workers.run(first)
        status = self.workers.status(first)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertEqual(status["session"], CLAUDE_FAKE_SESSION)
        resumed = self.workers.resume(first, "please finish it")
        self.assertEqual(resumed["status"], "started", resumed)
        _, spec, _ = self.workers.read(resumed["call_id"])
        command = self.workers.command(spec, self.workers.calls / resumed["call_id"],
                                       CLAUDE_FAKE_SESSION)
        self.assertIn("--resume", command)
        self.assertEqual(command[command.index("--resume") + 1], CLAUDE_FAKE_SESSION)
        self.assertNotIn("--no-session-persistence", command)  # the session must persist

    def test_report_repair_launch_pins_the_read_only_tools(self):
        call_id = self.start_claude_call(tools=["read", "grep", "find", "ls", "write"],
                                         runtime="claude")
        _, spec, _ = self.workers.read(call_id)
        repair = self.workers.command(spec, self.workers.calls / call_id,
                                      CLAUDE_FAKE_SESSION, report_only=True)
        tools = repair[repair.index("--tools") + 1]
        self.assertEqual(tools, "Read,Grep,Glob,LS")
        self.assertEqual(spec["claude"]["repair_add_dirs"],
                         [str(self.workers.scratch(call_id))])

    def test_reviewer_launch_is_exact(self):
        # A review-role call: the read-only reviewer boundary (the scratch and
        # the CLI's own config dir writable, never the repository) and the
        # read-only tool mapping; the reviewer identity follows the claude
        # worker when no reviewer layer names one.
        from test_integrations import integration_fixture
        cfg, repo, memory, _ = integration_fixture(self.root / "review-integration")
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=repo, check=True)
        (repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True)
        cfg.claude_bin, cfg.pi_bin, cfg.codex_bin = str(self.fake), "/usr/bin/true", "/usr/bin/true"
        cfg.review_backend, cfg.ocr_model = None, None
        cfg.scratch_dir = str(self.root / "scratch")
        cfg.worker_resume_delays = []
        cfg.roles = {"worker": {"runtime": "claude", "model": "claude-sonnet-5",
                                "effort": "high"}}
        workers = WorkerCalls(cfg, self.store, self.root / "home")
        runner = ClaudeScriptedPopen(self.fake, [{"text": review_report_text()}])
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        stage = {"title": "review", "task": "review the work", "acceptance": "reviewed",
                 "role": "task_review"}
        started = workers.start(repo, stage, ["read", "grep", "find", "ls"],
                                mode="superpowers", runtime="claude")
        self.assertEqual(started["status"], "started", started)
        call_id = started["call_id"]
        call_dir, spec, _ = workers.read(call_id)
        self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                         ("claude", "claude-sonnet-5", "high"))
        answer = workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["role"], "task_review")
        command = workers.command(spec, workers.calls / call_id, None)
        self.assertEqual(command[command.index("--tools") + 1], "Read,Grep,Glob,LS")
        scratch = workers.scratch(call_id)
        self.assertEqual(runner.environments[0]["CLAUDE_CODE_TMPDIR"], str(scratch / "claude-tmp"))
        self.assertTrue((scratch / "claude-tmp").is_dir())
        self.assertEqual(command[command.index("--add-dir") + 1:], [str(scratch)])
        text = (workers.calls / call_id / "sandbox.sb").read_text()
        self.assertIn(f'(subpath "{scratch}")', text)
        self.assertNotIn(f'(subpath "{repo}")', text)
        prompt = (call_dir / "prompt.txt").read_text()
        self.assertIn("independent reviewer", prompt)
        self.assertIn("Only your scratch is writable", prompt)

    def test_claude_answer_golden(self):
        from agent_harness.runtimes.claude import claude_answer
        report = json.dumps(CLAUDE_FAKE_REPORT)
        self.assertEqual(claude_answer(claude_worker_stream(report), "", 0), report)
        # One enclosing ```json fence is normalized away exactly as the other
        # answer readers do; prose around it is kept.
        fenced = claude_worker_stream("```json\n{\"complete\": true}\n```")
        self.assertEqual(claude_answer(fenced, "", 0), '{"complete": true}')
        prose = claude_worker_stream("report follows\n```json\n{\"a\": 1}\n```\nend")
        self.assertEqual(claude_answer(prose, "", 0),
                         'report follows\n```json\n{"a": 1}\n```\nend')
        # A torn line before the last one never parses.
        with self.assertRaises(ProviderError) as torn:
            claude_answer('{"type": "system"}\nnot json\n{"type": "result"}\n', "", 0)
        self.assertIn("Unreadable claude output", str(torn.exception))
        # A stream that never reached its result event: transient.
        with self.assertRaises(ProviderError) as stopped:
            claude_answer('{"type": "system", "subtype": "init", "session_id": "s"}\n',
                          "boom", 0)
        self.assertTrue(stopped.exception.transient)
        self.assertIn("result event", str(stopped.exception))
        # A crashed or killed CLI that reports nothing at all (nonzero exit,
        # no result event, empty stderr — an OOM kill or native crash) is
        # transient (codex_answer's rule), never a permanent failure whose
        # message is literally "{}": the checkpointed worktree resumes the
        # stage instead of failing the call (the OCR review's finding).
        for raw in ("", '{"type": "system", "subtype": "init", "session_id": "s"}\n'):
            with self.subTest(raw=raw):
                with self.assertRaises(ProviderError) as silent:
                    claude_answer(raw, "", 137)
                self.assertTrue(silent.exception.transient)
                self.assertIn("without reporting an error", str(silent.exception))
                self.assertNotEqual(str(silent.exception), "{}")
        # A rejected rate_limit_event still classifies as drained even
        # without a result event or stderr — it is itself a report.
        with self.assertRaises(ProviderError) as rejected_only:
            claude_answer(json.dumps({"type": "rate_limit_event",
                                      "rate_limit_info": {"status": "rejected",
                                                          "resetsAt": 1900000001}}) + "\n",
                          "", 1)
        self.assertTrue(rejected_only.exception.exhausted)
        self.assertEqual(rejected_only.exception.reset_at, 1900000001.0)
        # The drained contract the manager path already recognises: a
        # rejected rate_limit_event plus an error result — exhausted with the
        # event's reset epoch.
        reset = 1900000001
        drained = (json.dumps({"type": "rate_limit_event",
                               "rate_limit_info": {"status": "rejected", "resetsAt": reset}})
                   + "\n"
                   + json.dumps({"type": "result", "subtype": "error_during_execution",
                                 "is_error": True,
                                 "result": "You've hit your usage limit. It will reset."}) + "\n")
        with self.assertRaises(ProviderError) as exhausted:
            claude_answer(drained, "", 1)
        self.assertTrue(exhausted.exception.exhausted)
        self.assertEqual(exhausted.exception.reset_at, float(reset))
        # An error result with limit text but no rate event still classifies.
        with self.assertRaises(ProviderError) as limited:
            claude_answer(json.dumps({"type": "result", "is_error": True,
                                      "result": "usage limit reached"}) + "\n", "", 1)
        self.assertTrue(limited.exception.exhausted)
        # A transient transport failure classifies as transient.
        with self.assertRaises(ProviderError) as transient:
            claude_answer(json.dumps({"type": "result", "is_error": True,
                                      "result": "connection reset by peer"}) + "\n", "", 1)
        self.assertTrue(transient.exception.transient)
        # An empty result never answers.
        with self.assertRaises(ProviderError) as empty:
            claude_answer(claude_worker_stream(""), "", 0)
        self.assertIn("empty", str(empty.exception))

    def test_claude_stream_pump_golden(self):
        from agent_harness.runtimes.claude import copy_claude_stream
        lines = claude_worker_stream("report")
        with tempfile.TemporaryDirectory() as tmp:
            activity = Path(tmp) / "activity.json"
            sessions = []
            stream = lines + json.dumps({"type": "assistant", "session_id": "s", "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_9",
                                                    "name": "Bash",
                                                    "input": {"command": "sleep 60"}}]}}) + "\n"
            out = io.StringIO()
            copy_claude_stream(io.StringIO(stream), out, activity, sessions.append)
            self.assertEqual(out.getvalue(), stream)
            self.assertEqual(sessions, [CLAUDE_FAKE_SESSION])
            data = json.loads(activity.read_text())
            self.assertEqual([tool["id"] for tool in data["running"]], ["toolu_9"])
            self.assertEqual(data["running"][0]["tool"], "Bash")
            self.assertEqual(data["running"][0]["target"], "sleep 60")
            self.assertEqual(data["usage"],
                             {"input_tokens": 40, "cache_read_input_tokens": 0,
                              "output_tokens": 20})

    def test_execute_parses_the_answer_and_records_the_session(self):
        call_id = self.start_claude_call(tools=["read", "write"], runtime="claude")
        call_dir, spec, _ = self.workers.read(call_id)
        self.scripted({"text": json.dumps(CLAUDE_FAKE_REPORT)})
        answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["summary"], "claude greeting")
        self.assertEqual((call_dir / "response.txt").read_text(), answer)
        self.assertEqual(self.workers.status(call_id)["session"], CLAUDE_FAKE_SESSION)
        activity = json.loads((call_dir / "activity.json").read_text())
        self.assertEqual(activity["usage"]["input_tokens"], 40)
        # The launch: the seatbelt wrapper around the claude argv, the prompt
        # on stdin, the cwd the call's workdir, the child environment free of
        # host markers with the guard-first PATH.
        launch = self.runner.launches[0]
        self.assertEqual(launch[:3], ["/usr/bin/sandbox-exec", "-f",
                                      str(self.workers.calls / call_id / "sandbox.sb")])
        self.assertEqual(self.runner.cwd, str(self.repo))
        env = self.runner.environments[0]
        self.assertEqual(env["AGENT_MANAGER_JOB"], call_id)
        self.assertEqual(env["TMPDIR"], f"{self.workers.scratch(call_id)}/")
        self.assertEqual(env["CLAUDE_CODE_TMPDIR"], str(self.workers.scratch(call_id) / "claude-tmp"))
        self.assertTrue((self.workers.scratch(call_id) / "claude-tmp").is_dir())
        self.assertTrue(env["PATH"].startswith(f"{self.workers.scratch(call_id)}/bin:"))
        self.assertNotIn("ORCA_USER_DATA_PATH", env)

    def test_drained_run_is_typed_and_recorded_on_the_claude_account(self):
        call_id = self.start_claude_call(tools=["read"], runtime="claude")
        reset = 1900000001
        drained = (json.dumps({"type": "rate_limit_event",
                               "rate_limit_info": {"status": "rejected", "resetsAt": reset}})
                   + "\n"
                   + json.dumps({"type": "result", "subtype": "error_during_execution",
                                 "is_error": True,
                                 "result": "You've hit your usage limit. It will reset."}) + "\n")
        self.scripted({"stream": drained, "returncode": 1})
        self.workers.run(call_id)
        status = self.workers.status(call_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["failure"]["kind"], "exhausted")
        self.assertEqual(status["failure"]["reset_at"], float(reset))
        # The exhaustion belongs to the claude account, never the zai primary.
        self.assertEqual(self.store.meta("quota_claude")["reset_at"], float(reset))
        self.assertIsNone(self.store.meta("quota_zai"))

    def test_integrated_prompt_carries_the_ponytail_baseline(self):
        from test_integrations import integration_fixture
        cfg, repo, memory, _ = integration_fixture(self.root / "integration")
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=repo, check=True)
        (repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True)
        cfg.claude_bin, cfg.pi_bin, cfg.codex_bin = str(self.fake), "/usr/bin/true", "/usr/bin/true"
        cfg.scratch_dir = str(self.root / "scratch")
        cfg.worker_resume_delays = []
        cfg.roles = {"worker": {"runtime": "claude", "model": "claude-sonnet-5",
                                "effort": "high"}}
        workers = WorkerCalls(cfg, self.store, self.root / "home")
        runner = ClaudeScriptedPopen(self.fake, [{"text": claude_role_report()}])
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        started = workers.start(
            repo, {"title": "greeting", "task": "write greeting", "acceptance": "exists",
                   "role": "implement", "skills": ["ecc:python-patterns"]},
            tools=["read", "write"], mode="superpowers", runtime="claude")
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = workers.read(started["call_id"])
        answer = workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["summary"], "claude greeting")
        prompt = (call_dir / "prompt.txt").read_text()
        baseline = (Path(spec["integrations"]["pony_prompt"])).read_text()
        self.assertIn(baseline, prompt)
        self.assertIn("Worker runtime: claude", prompt)
        self.assertIn("no remember/recall, mcp or graph_query tools", prompt)
        manifest = spec["integrations"]
        self.assertEqual(manifest["worker_runtime"], "claude")
        self.assertEqual(manifest["native_extensions"], [])
        self.assertIsNone(manifest["memory_dir"])


if __name__ == "__main__":  # pragma: no cover
    import unittest
    unittest.main()
