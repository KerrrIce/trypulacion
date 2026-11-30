"""Installed-jcode acceptance through full worker calls; dummy endpoint only."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import host_only
import jcode_fake_openai
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_integrations import integration_fixture
from test_worker import git


class RealJcodeIntegrationTests(unittest.TestCase):
    def setUp(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        environment = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                                   if not k.startswith("JCODE_")}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        binary = shutil.which("jcode")
        if not binary:
            self.skipTest("installed jcode unavailable")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, _, _ = integration_fixture(self.root)
        self.cfg.integration_sources.pop("pi_memory")
        self.cfg.memory_dir = None
        git(self.repo, "init", "-q")
        self.home = self.root / "home"
        self.home.mkdir()
        key = self.root / "fixture.env"
        key.write_text("ZHIPU_API_KEY=real-jcode-integration-dummy-only\n")
        self.script = []
        self.log = self.root / "requests.ndjson"
        self.server, port = jcode_fake_openai.serve(0, str(self.log), self.script)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cfg.jcode = {"bin": str(Path(binary).resolve()), "env_file": str(key),
                          "api_key_env": "ZHIPU_API_KEY", "base_url": f"http://127.0.0.1:{port}/v1"}
        self.cfg.scratch_dir = str(self.root / "scratch")
        self.cfg.worker_resume_delays = []
        self.cfg.call_timeout_seconds = 90
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.addCleanup(self.store.db.close)
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.stage = {"title": "offline qualification", "task": "perform the assigned check",
                      "acceptance": "valid role report", "role": "implement",
                      "skills": ["ecc:error-handling"]}

    def report(self, role="implement"):
        report = {"report_version": "2", "role": role, "summary": "offline qualified",
                  "complete": True, "status": "done", "questions": [], "risks": "",
                  "checks": [{"command": "fixture", "passed": True, "evidence": "local only"}]}
        if role == "task_review":
            report.update(spec_verdict="pass", quality_verdict="pass", findings=[],
                          reviewed_base="base", reviewed_head="head")
        return json.dumps(report)

    def start(self, stage, tools):
        result = self.workers.start(self.repo, stage, tools=tools, runtime="jcode")
        self.assertEqual(result["status"], "started", result)
        status = self.workers.wait(result["call_id"], 120)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertTrue(status["complete"], status.get("report"))
        _, spec, _ = self.workers.read(result["call_id"])
        for root in (self.workers.calls / result["call_id"], self.workers.scratch(result["call_id"])):
            for path in root.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    self.assertFalse(b"real-jcode-integration-dummy-only" in path.read_bytes(),
                                     f"credential leaked into {path}")
        requests = [json.loads(line)["body"] for line in self.log.read_text().splitlines()
                    if json.loads(line)["method"] == "POST"]
        return result, spec, requests

    def test_real_skills_overlay_and_tool_write(self):
        self.script.extend([{"tool": "bash", "args": {"command": "printf qualified > qualified.txt",
                                                       "intent": "write fixture"}},
                            {"text": self.report()}])
        marker = "large-task-" + "abcdefghij" * 100 + "-task-end"
        _, spec, requests = self.start({**self.stage, "task": marker}, ["read", "bash"])
        self.assertEqual((self.repo / "qualified.txt").read_text(), "qualified")
        encoded = json.dumps(requests[0])
        self.assertIn(marker, encoded)
        self.assertIn("PONYTAIL MODE ACTIVE", encoded)
        self.assertIn("jcode runtime mapping", encoded)
        self.assertIn("error-handling", encoded)
        self.assertEqual({t["function"]["name"] for t in requests[0]["tools"]}, {"read", "bash"})
        self.assertEqual(requests[0]["reasoning_effort"], "max")
        self.assertEqual(requests[0]["thinking"]["type"], "enabled")
        home = Path(spec["jcode"]["home"])
        self.assertEqual(sorted(p.name for p in (home / "skills").iterdir()), ["error-handling"])
        self.assertIsNone(spec["integrations"]["memory_dir"])
        self.assertEqual(spec["integrations"]["native_extensions"], [])

    def test_real_quota_error_sets_the_shared_worker_cooldown(self):
        reset = (datetime.now(ZoneInfo(self.cfg.timezone)) + timedelta(days=7)).replace(microsecond=0)
        self.script.append({"status": 429, "body": {"error": {"code": "1310", "message":
            "Weekly/Monthly Limit Exhausted. Your limit will reset at " + reset.strftime("%Y-%m-%d %H:%M:%S")}}})
        self.cfg.call_timeout_seconds = 240
        self.cfg.save(self.home / "config.json")
        started = self.workers.start(self.repo, self.stage, tools=["read"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        status = self.workers.wait(started["call_id"], 260)
        self.assertEqual(status["state"], "failed", status)
        self.assertEqual(status["failure"]["kind"], "exhausted", status["failure"])
        self.assertEqual(status["failure"]["reset_at"], reset.timestamp())
        self.assertEqual(self.store.meta("quota_zai")["blocked_until"], reset.timestamp())
        stage = {key: self.stage[key] for key in ("title", "task", "acceptance")}
        for runtime in ("pi", "jcode"):
            refused = self.workers.start(self.repo, stage, mode="legacy", runtime=runtime)
            self.assertEqual(refused["status"], "worker_drained", refused)
            self.assertEqual(refused["reset_at"], reset.timestamp())

    def test_real_reviewer_tools_and_write_boundary(self):
        (self.repo / "source.txt").write_text("read-only source\n")
        self.script.extend([{"tool": "read", "args": {"file_path": "source.txt", "intent": "inspect source"}},
                            {"text": self.report("task_review")}])
        result, spec, requests = self.start({**self.stage, "role": "task_review"}, ["read", "grep"])
        self.assertEqual({t["function"]["name"] for t in requests[0]["tools"]}, {"read", "agentgrep"})
        self.assertEqual(spec["writable_paths"], [])
        self.assertFalse("Only your memory store and scratch are writable" in json.dumps(requests[0]),
                         "jcode reviewer prompt advertises a nonexistent memory grant")
        profile = self.workers.calls / result["call_id"] / "sandbox.sb"
        attempted = subprocess.run(["/usr/bin/sandbox-exec", "-f", str(profile), "/bin/sh", "-c",
                                    "printf changed > source.txt"], cwd=spec["cwd"], capture_output=True)
        self.assertNotEqual(attempted.returncode, 0)
        self.assertEqual((Path(spec["cwd"]) / "source.txt").read_text(), "read-only source\n")
        self.assertEqual((self.repo / "source.txt").read_text(), "read-only source\n")


if __name__ == "__main__":
    unittest.main()
