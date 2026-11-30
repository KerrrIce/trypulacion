"""B2: the optional jcode worker runtime — configuration, readiness gates,
the exact launch command/environment and the per-call isolated JCODE_HOME,
driven by a fake jcode CLI.

Stage B3 owns the strict answer parsing, trace/activity and session copying,
so those behaviours are not asserted here. Launch tests that need a real
(nested) sandbox-exec carry the OUTER-HOST-ONLY marker: they run on the
manager's outer host, never inside a worker sandbox (AM-010).
"""
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
import warnings
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness.config import GRAPH_TOOLS, MEMORY_TOOLS, MCP_TOOLS, WORKER_TOOLS
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.jcode import (DEFAULT_JCODE, JCODE_ISOLATION, JCODE_WORKER_MODEL, SUPPORTED_JCODE_VERSIONS,
                                 JcodeSetupError, config_toml, ensure_pinned_jcode_home,
                                 jcode_tool_map, parse_jcode, prepare_jcode_home, read_api_key, resolve_jcode_bin)
from agent_harness.providers import CLIProviders, ProviderError
from agent_harness import cli
from agent_harness.sandbox import PARENT_PYTHONPATH
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_worker import STAGE, FolderTestCase, git

FAKE_JCODE = '''#!/usr/bin/env python3
import json, os, sys
if len(sys.argv) > 1 and sys.argv[1] == "version":
    print(json.dumps({"version": "v0.99.1 (7206efd0c)", "semver": "0.99.1", "base_semver": "0.99.1",
                      "update_semver": "0.99.1", "git_hash": "7206efd0c", "release_build": True}))
    sys.exit(0)
home = os.environ["JCODE_HOME"]
with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
    json.dump({"argv": sys.argv, "cwd": os.getcwd(), "env": dict(os.environ),
               "config": open(os.path.join(home, "config.toml")).read()}, seen)
sessions = os.path.join(home, "sessions")
os.makedirs(sessions, exist_ok=True)
sid = "sess-f1"
open(os.path.join(sessions, sid + ".json"), "w").write(json.dumps({"session_id": sid, "messages": []}))
def emit(event):
    print(json.dumps(event), flush=True)
report = {"summary": "jcode greeting", "complete": True, "risks": "none",
          "checks": [{"command": "write greeting", "passed": True, "evidence": "hello"}]}
emit({"type": "start", "session_id": sid, "provider": "zai-harness", "model": "glm-5.3-flash"})
emit({"type": "connection_type", "connection": "https"})
emit({"type": "text_delta", "text": json.dumps(report)})
emit({"type": "message_end", "stop_reason": "stop"})
emit({"type": "done", "text": json.dumps(report), "session_id": sid, "provider": "zai-harness",
      "model": "glm-5.3-flash", "stop_reason": "stop",
      "usage": {"input_tokens": 10, "output_tokens": 5}})
'''

FAKE_KEY = "zai-fake-key-b2"

# Worker runners are detached on purpose and outlive the Popen that started them.
warnings.filterwarnings("ignore", message=r"subprocess \d+ is still running", category=ResourceWarning)

# A stand-in for Pi for the default-runtime check: one clean final event.
FAKE_PI_OK = '''#!/usr/bin/env python3
import json
report = {"summary": "pi greeting", "complete": True, "risks": "none", "checks": []}
print(json.dumps({"type": "agent_end", "willRetry": False, "messages": [{"role": "assistant",
      "provider": "zai", "model": "glm-5.3", "stopReason": "stop",
      "content": [{"type": "text", "text": json.dumps(report)}]}]}))
'''


class JcodeConfigTests(unittest.TestCase):
    def save(self, **fields):
        path = Path(tempfile.mkdtemp()) / "config.json"
        path.write_text(json.dumps({**json.loads(json.dumps(Config().__dict__)), **fields}))
        return path

    def test_defaults_keep_pi_as_the_worker_runtime(self):
        cfg = Config.load(self.save())
        self.assertEqual(cfg.worker_runtime, "pi")
        self.assertIsNone(cfg.jcode)
        self.assertEqual(parse_jcode(cfg.jcode), DEFAULT_JCODE)

    def test_worker_runtime_is_strict_and_pi_stays_the_default(self):
        self.assertEqual(Config.load(self.save(worker_runtime="jcode")).worker_runtime, "jcode")
        for bad in ("codex", "", 1, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                Config.load(self.save(worker_runtime=bad))

    def test_jcode_section_is_strict(self):
        good = {"bin": "/opt/jcode/jcode", "env_file": "~/keys/zai.env", "api_key_env": "ZAI_KEY",
                "base_url": "http://127.0.0.1:8123/v1"}
        self.assertEqual(parse_jcode(Config.load(self.save(jcode=good)).jcode), good)
        bad_sections = [
            {"bin": "jcode"},
            {**good, "extra": 1},
            {**good, "bin": "jcode;rm -rf"},
            {**good, "bin": "/path\x00/jcode"},
            {**good, "bin": ""},
            {**good, "env_file": "relative.env"},
            {**good, "api_key_env": "9KEY"},
            {**good, "api_key_env": "BAD-NAME"},
            {**good, "api_key_env": ""},
            {**good, "base_url": "ftp://x/"},
            {**good, "base_url": "https://x/'quoted'"},
            {**good, "base_url": ""},
            "jcode",
        ]
        for bad in bad_sections:
            with self.assertRaises(ValueError, msg=json.dumps(bad)):
                Config.load(self.save(jcode=bad))


class JcodeUnitTests(unittest.TestCase):
    def test_pinned_config_cannot_write_through_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            settings = {"base_url": "http://127.0.0.1:9000/v1"}
            home, digest = prepare_jcode_home(root / "scratch", settings)
            outside = root / "outside-call"
            outside.write_text("precious bytes\n")
            config = home / "config.toml"
            config.unlink()
            config.symlink_to(outside)
            with self.assertRaises(JcodeSetupError):
                ensure_pinned_jcode_home({"home": str(home), "settings": settings, "config_hash": digest})
            self.assertEqual(outside.read_text(), "precious bytes\n")

    def test_changed_or_missing_pinned_config_is_refused(self):
        for missing in (False, True):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                settings = {"base_url": "http://127.0.0.1:9000/v1"}
                home, digest = prepare_jcode_home(Path(tmp).resolve(), settings)
                config = home / "config.toml"
                config.unlink() if missing else config.write_text("changed\n")
                with self.assertRaises(JcodeSetupError):
                    ensure_pinned_jcode_home({"home": str(home), "settings": settings, "config_hash": digest})
                self.assertEqual(config.exists(), not missing)

    def test_config_toml_is_the_measured_profile_deterministic_and_valid(self):
        text = config_toml("http://127.0.0.1:9000/v1")
        expected = ('[providers.zai-harness]\n'
                    'type = "openai-compatible"\n'
                    'base_url = "http://127.0.0.1:9000/v1"\n'
                    'api_key_env = "HARNESS_ZAI_KEY"\n'
                    'supports_reasoning_effort = true\n'
                    'extra_body = { thinking = { type = "enabled" } }\n'
                    '\n'
                    '[[providers.zai-harness.models]]\n'
                    'id = "glm-5.3-flash"\n'
                    'reasoning = true\n'
                    'reasoning_effort = "max"\n')
        self.assertEqual(text, expected)
        self.assertEqual(config_toml("http://127.0.0.1:9000/v1"), text)
        self.assertEqual(tomllib.loads(text), {"providers": {"zai-harness": {
            "type": "openai-compatible", "base_url": "http://127.0.0.1:9000/v1",
            "api_key_env": "HARNESS_ZAI_KEY", "supports_reasoning_effort": True,
            "extra_body": {"thinking": {"type": "enabled"}},
            "models": [{"id": JCODE_WORKER_MODEL, "reasoning": True, "reasoning_effort": "max"}]}}})
        with tempfile.TemporaryDirectory() as tmp:
            home, digest = prepare_jcode_home(Path(tmp), {"base_url": "http://127.0.0.1:9000/v1",
                                                          "api_key_env": "HARNESS_ZAI_KEY"})
            self.assertEqual((home / "config.toml").read_text(), text)
            self.assertEqual(digest, hashlib.sha256(text.encode()).hexdigest())
            self.assertEqual(sorted(path.name for path in home.iterdir()), ["config.toml"])

    def test_config_toml_escaping_holds_even_for_hostile_values(self):
        # Profile validation refuses these values; the generator must still
        # never let one break out of a TOML string (stdlib escaping only).
        text = config_toml('http://x/"\\')
        parsed = tomllib.loads(text)
        provider = parsed["providers"]["zai-harness"]
        self.assertEqual(provider["base_url"], 'http://x/"\\')
        self.assertEqual(provider["api_key_env"], "HARNESS_ZAI_KEY")

    def test_read_api_key_extracts_only_the_configured_variable(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "zai.env"
            env_file.write_text("# comment\nOTHER=ignored\nexport ZHIPU_API_KEY='sk-secret'\nBROKEN LINE\n")
            self.assertEqual(read_api_key(env_file, "ZHIPU_API_KEY"), "sk-secret")
            with self.assertRaises(ValueError):
                read_api_key(env_file, "ZHIPU_API_KEY2")
            missing = Path(tmp) / "gone.env"
            with self.assertRaises(ValueError):
                read_api_key(missing, "ZHIPU_API_KEY")

    def test_tool_mapping_admits_only_the_five_jcode_tools(self):
        self.assertEqual(jcode_tool_map(["read", "write", "edit", "grep", "find", "ls", "bash"]),
                         ["read", "write", "edit", "agentgrep", "bash"])
        self.assertEqual(jcode_tool_map(["read", "grep", "find", "ls"]), ["read", "agentgrep"])
        self.assertEqual(jcode_tool_map(["bash", "grep", "bash"]), ["bash", "agentgrep"])
        everything = jcode_tool_map([*WORKER_TOOLS, *MEMORY_TOOLS, *MCP_TOOLS, *GRAPH_TOOLS])
        self.assertEqual(set(everything), {"read", "write", "edit", "bash", "agentgrep"})
        self.assertEqual(jcode_tool_map(["mcp"]), [])
        self.assertEqual(jcode_tool_map([]), [])

    def test_command_builder_is_exact_and_resumes_only_when_asked(self):
        providers = CLIProviders(Config(), None)
        self.assertEqual(providers.jcode_command("/bin/jcode", "/work", ["read", "grep"], resume="sid9"),
                         ["/bin/jcode", "run", "--ndjson", "--no-update", "-C", "/work",
                          "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                          "--tools", "read,agentgrep", "--resume", "sid9"])
        plain = providers.jcode_command("/bin/jcode", "/work", ["read"])
        self.assertNotIn("--resume", plain)
        # An empty selection really disables the base tools (B1 §2).
        empty = providers.jcode_command("/bin/jcode", "/work", ["mcp"])
        self.assertNotIn("--tools", empty)
        self.assertIn("--disable-base-tools", empty)

    def test_minimal_jcode_answer_plumbing(self):
        # Launch plumbing also uses the strict event parser after B3 integration.
        report = "```json\n{\"complete\": true}\n```"
        events = "\n".join([json.dumps({"type": "start", "provider": "zai-harness", "model": "glm-5.3-flash"}),
                            json.dumps({"type": "text_delta", "text": report}),
                            json.dumps({"type": "message_end", "stop_reason": "stop"}),
                            json.dumps({"type": "done", "text": report})]) + "\n"
        self.assertEqual(CLIProviders.jcode_answer(events, "", 0), '{"complete": true}')
        exhausted = ('Error: chat request failed\n  status: 429 Too Many Requests\n'
                     '  response: {"error": {"code": "1310", "message": "Weekly/Monthly Limit Exhausted. '
                     'Your limit will reset at 2026-11-01 00:00:00"}}\n')
        with self.assertRaises(ProviderError) as caught:
            CLIProviders.jcode_answer("", exhausted, 1, timezone="Asia/Shanghai")
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(datetime.datetime.fromtimestamp(caught.exception.reset_at,
                                                         ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
                         "2026-11-01 00:00:00")
        with self.assertRaises(ProviderError) as torn:
            CLIProviders.jcode_answer(json.dumps({"type": "start", "provider": "zai-harness",
                                                 "model": "glm-5.3-flash"}) + "\n", "", 0)
        self.assertTrue(torn.exception.transient)


class JcodeCallTestCase(FolderTestCase):
    """A repository, a fake jcode CLI and a configured profile home."""

    def setUp(self):
        super().setUp()
        # The controller environment of a harness that itself runs inside a
        # jcode session carries JCODE_* switches; the runtime refuses those,
        # so tests scrub them exactly as an interactive controller would not
        # have them (the child environment is scrubbed by the runtime itself).
        self._inherited_jcode = {key: value for key, value in os.environ.items() if key.startswith("JCODE_")}
        for key in self._inherited_jcode:
            os.environ.pop(key, None)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.memory = self.root / "memory"
        for path in (self.home, self.bin, self.memory):
            path.mkdir()
        self.fake = self.bin / "jcode"
        self.fake.write_text(FAKE_JCODE)
        self.fake.chmod(0o700)
        self.key_file = self.root / "zai.env"
        self.key_file.write_text("# jcode env\nexport ZHIPU_API_KEY='" + FAKE_KEY + "'\nOTHER=ignored\n")
        self.store = Store(self.home / ".runtime")
        self.configure()

    def configure(self, **jcode):
        runtime_jcode = jcode.pop("_runtime_jcode", False)
        section = {"bin": str(self.fake), "env_file": str(self.key_file), "api_key_env": "ZHIPU_API_KEY",
                   "base_url": "https://api.z.ai/api/coding/paas/v4", **jcode}
        Config(profile="manager", pi_bin=str(self.bin / "pi"), scratch_dir=str(self.root / "scratch"),
               jcode=section, worker_runtime="jcode" if runtime_jcode else "pi",
               # A sandboxed controller cannot nest sandbox-exec, so a launch
               # there is transient; fail fast instead of waiting out retries.
               worker_resume_delays=[]).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        os.environ.update(self._inherited_jcode)
        super().tearDown()

    def settled(self, call_id, timeout=30):
        """Wait for a terminal state; inside a worker sandbox the sandboxed
        launch itself cannot nest, so the call fails after the launch was
        recorded — the outer-host class asserts the finished run."""
        status = self.workers.wait(call_id, timeout)
        self.assertNotIn(status["state"], ("starting", "running"), status)
        return status


class JcodeStartTests(JcodeCallTestCase):
    """Readiness gates and recorded launch facts: no sandbox nesting needed."""

    def test_jcode_refuses_an_effort_override(self):
        with self.assertRaisesRegex(ValueError, "fixed max effort"):
            self.workers.start(self.repo, STAGE, runtime="jcode", effort="low")

    def test_cli_preserves_an_empty_jcode_tool_selection(self):
        stage = self.root / "stage.json"
        stage.write_text(json.dumps(STAGE))
        args = cli.parser().parse_args(["worker", "start", "--folder", str(self.repo), "--stage", str(stage),
                                        "--runtime", "jcode", "--tools", ""])
        with mock.patch.object(self.workers, "start", return_value={"status": "started"}) as start, \
                mock.patch("builtins.print"):
            self.assertEqual(cli.worker_command(args, self.workers), 0)
        self.assertEqual(start.call_args.args[2], [])

    def test_start_pins_runtime_home_and_deterministic_config(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        tools = ["read", "write", "edit", "grep", "find", "ls", "bash"]
        started = self.workers.start(self.repo, STAGE, tools=tools, runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "jcode")
        status = self.settled(started["call_id"])
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(spec["worker_runtime"], "jcode")
        self.assertEqual(spec["model"], "glm-5.3-flash")
        home = self.workers.scratch(started["call_id"]) / "jcode-home"
        self.assertEqual(spec["jcode"]["home"], str(home))
        self.assertEqual(spec["jcode"]["version"], SUPPORTED_JCODE_VERSIONS[0])
        text = (home / "config.toml").read_text()
        self.assertEqual(text, config_toml("https://api.z.ai/api/coding/paas/v4"))
        self.assertEqual(spec["jcode"]["config_hash"], hashlib.sha256(text.encode()).hexdigest())
        # Nothing else is pinned into the home: no MCP file, no skills (B4).
        self.assertFalse((home / "mcp.json").exists())
        self.assertFalse((home / "skills").exists())
        call_dir = self.workers.calls / started["call_id"]
        prompt = (call_dir / "prompt.txt").read_text()
        self.assertEqual(status["command"],
                         ["/usr/bin/sandbox-exec", "-f", str(call_dir / "sandbox.sb"),
                          str(self.fake), "run", "--ndjson", "--no-update", "-C", str(self.repo),
                          "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                          "--tools", "read,write,edit,agentgrep,bash", prompt])
        profile = (call_dir / "sandbox.sb").read_text()
        self.assertIn(f'(subpath "{self.repo}")', profile)
        self.assertIn(f'(subpath "{self.workers.scratch(started["call_id"])}")', profile)
        self.assertNotIn(f'(subpath "{Path.home() / ".pi"}")', profile)
        self.assertNotIn(f'(subpath "{Path.home() / ".jcode"}")', profile)
        self.assertIn(f'(literal "{self.repo / ".git" / "config"}")', profile)

    def test_the_api_key_never_reaches_any_recorded_artifact(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        started = self.workers.start(self.repo, STAGE, tools=["read"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        self.settled(started["call_id"])
        call_dir = self.workers.calls / started["call_id"]
        for path in sorted(call_dir.rglob("*")):
            if path.is_file():
                self.assertNotIn(FAKE_KEY, path.read_text(errors="replace"), str(path))
        home = self.workers.scratch(started["call_id"]) / "jcode-home"
        for path in sorted(home.rglob("*")):
            if path.is_file():
                self.assertNotIn(FAKE_KEY, path.read_text(errors="replace"), str(path))

    def test_missing_binary_is_needs_setup_before_anything_runs(self):
        self.configure(bin=str(self.bin / "absent"))
        result = self.workers.start(self.repo, STAGE, runtime="jcode")
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("not found", result["reason"])
        self.assertTrue(result["next"])
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/agent-manager/"), "")

    def test_untested_version_is_needs_setup_before_any_model_access(self):
        self.fake.write_text(FAKE_JCODE.replace('"semver": "0.99.1"', '"semver": "0.98.0"'))
        result = self.workers.start(self.repo, STAGE, runtime="jcode")
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("0.98.0", result["reason"])
        self.assertIn("0.99.1", result["reason"])
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])

    def test_broken_version_report_is_needs_setup(self):
        self.fake.write_text("#!/usr/bin/env python3\nprint('garbage')\n")
        self.fake.chmod(0o700)
        result = self.workers.start(self.repo, STAGE, runtime="jcode")
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("version", result["reason"])

    def test_missing_key_file_is_needs_setup(self):
        self.configure(env_file=str(self.root / "gone.env"))
        result = self.workers.start(self.repo, STAGE, runtime="jcode")
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("missing", result["reason"])
        self.assertIn("ZHIPU_API_KEY", result["next"])

    def test_key_file_without_the_variable_is_needs_setup(self):
        self.key_file.write_text("SOMETHING_ELSE=1\n")
        result = self.workers.start(self.repo, STAGE, runtime="jcode")
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("does not define ZHIPU_API_KEY", result["reason"])
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])

    def test_inherited_jcode_switches_are_refused(self):
        os.environ["JCODE_GATEWAY_ENABLED"] = "1"
        try:
            result = self.workers.start(self.repo, STAGE, runtime="jcode")
        finally:
            del os.environ["JCODE_GATEWAY_ENABLED"]
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("JCODE_GATEWAY_ENABLED", result["reason"])
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])

    def test_integrated_jcode_calls_are_supported_and_report_real_gaps(self):
        from agent_harness import worker as worker_module
        import types
        real = worker_module.subprocess
        fake = types.SimpleNamespace(Popen=mock.Mock(return_value=types.SimpleNamespace(pid=4242)),
                                     DEVNULL=real.DEVNULL, STDOUT=real.STDOUT, run=real.run)
        with mock.patch.object(worker_module, 'subprocess', fake):
            result = self.workers.start(self.repo, {**STAGE, "role": "implement", "skills": []},
                                        mode="superpowers", runtime="jcode")
        self.assertEqual(result["status"], "started")
        self.assertTrue(any("superpowers" in warning for warning in result["warnings"]))

    def test_profile_default_runtime_is_honoured(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        self.configure(_runtime_jcode=True)
        started = self.workers.start(self.repo, STAGE)
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "jcode")
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(spec["worker_runtime"], "jcode")
        self.settled(started["call_id"])

    def test_pi_stays_the_default_runtime(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        pi = self.bin / "pi"
        pi.write_text(FAKE_PI_OK)
        pi.chmod(0o700)
        started = self.workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "pi")
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(spec["worker_runtime"], "pi")
        self.assertNotIn("jcode", spec)
        self.settled(started["call_id"])

    def test_resume_refuses_to_switch_runtimes(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        started = self.workers.start(self.repo, STAGE, runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        self.settled(started["call_id"])
        with self.assertRaises(ValueError) as caught:
            self.workers.resume(started["call_id"], "again", runtime="pi")
        self.assertIn("not portable", str(caught.exception))
        self.assertIn("jcode", str(caught.exception))
        # Retention of the runtime through a real resume (and the --resume
        # session flag) is asserted by the outer-host end-to-end class: the
        # jcode session exists only after a run that nested Seatbelt allows.

    def test_reviewer_command_maps_tools_and_drops_the_folder_root(self):
        bundle = self.store.root / "integration-bundles" / "b2reviewer"
        bundle.mkdir(parents=True)
        (bundle / "harness-mapping.md").write_text("mapping\n")
        manifest = {"bundle": str(bundle),
                    "hashes": {"harness-mapping.md": hashlib.sha256(b"mapping\n").hexdigest()},
                    "executables": [], "role": "task_review", "memory_dir": str(self.memory),
                    "skills": [], "tools": ["read", "grep", "find", "ls"], "worker_flags": []}
        settings = parse_jcode(self.cfg.jcode)
        pinned_home, digest = prepare_jcode_home(self.workers.scratch("r" * 12), settings)
        spec = {"call_id": "r" * 12, "folder": str(self.repo), "repository": str(self.repo),
                "cwd": str(self.repo), "tools": ["read", "grep", "find", "ls"],
                "writable_paths": [str(self.memory)], "worker_runtime": "jcode",
                "model": "glm-5.3", "effort": "max",
                "jcode": {"bin": str(self.fake), "version": "0.99.1",
                          "home": str(pinned_home), "config_hash": digest, "settings": settings},
                "integrations": manifest}
        call_dir = self.workers.calls / ("r" * 12)
        call_dir.mkdir(parents=True)
        command = self.workers.command(spec, call_dir, None)
        self.assertEqual(command[3:], [str(self.fake), "run", "--ndjson", "--no-update", "-C", str(self.repo),
                                       "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                                       "--tools", "read,agentgrep"])
        profile = (call_dir / "sandbox.sb").read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', profile)
        self.assertIn(f'(subpath "{self.workers.scratch("r" * 12)}")', profile)
        self.assertIn(f'(subpath "{self.memory}")', profile)


class JcodeEndToEndTests(JcodeCallTestCase):
    """The finished jcode run, as the fake child saw it (needs real Seatbelt)."""

    def setUp(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        super().setUp()

    def started(self, **options):
        options.setdefault("runtime", "jcode")
        result = self.workers.start(self.repo, STAGE, **options)
        self.assertEqual(result["status"], "started", result)
        status = self.workers.wait(result["call_id"], 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        return result, status

    def seen(self, call_id):
        return json.loads((self.workers.scratch(call_id) / "tmp" / "seen.json").read_text())

    def test_empty_tools_disable_the_base_tools(self):
        result, _ = self.started(tools=[])
        self.assertIn("--disable-base-tools", self.seen(result["call_id"])["argv"])

    def test_source_key_names_cannot_override_the_isolated_home(self):
        for variable in ("HOME", "JCODE_HOME"):
            with self.subTest(variable=variable):
                self.key_file.write_text(variable + "=" + FAKE_KEY + "\n")
                self.configure(api_key_env=variable)
                result, _ = self.started(tools=["read"])
                env = self.seen(result["call_id"])["env"]
                scratch = self.workers.scratch(result["call_id"])
                self.assertEqual(env["HOME"], str(scratch / "home"))
                self.assertEqual(env["JCODE_HOME"], str(scratch / "jcode-home"))
                self.assertEqual(env["HARNESS_ZAI_KEY"], FAKE_KEY)

    def test_profile_change_cannot_redirect_resume_or_retry(self):
        result, _ = self.started(tools=["read"])
        _, spec, _ = self.workers.read(result["call_id"])
        self.cfg.jcode["env_file"] = str(self.root / "different-key.env")
        env = self.workers.jcode_env(spec, {})
        self.assertEqual(env["HARNESS_ZAI_KEY"], FAKE_KEY)
        with self.assertRaisesRegex(ValueError, "configuration/executable changed"):
            self.workers.resume(result["call_id"], "continue")

    def test_absolute_executable_path_with_spaces_works(self):
        binary = self.bin / "jcode with spaces"
        binary.write_text(FAKE_JCODE)
        binary.chmod(0o700)
        self.configure(bin=str(binary))
        result, _ = self.started(tools=["read"])
        self.assertEqual(self.seen(result["call_id"])["argv"][0], str(binary))

    def test_retargeting_the_executable_alias_cannot_change_an_existing_call(self):
        alias = self.bin / "jcode-alias"
        alias.symlink_to(self.fake)
        self.configure(bin=str(alias))
        result, _ = self.started(tools=["read"])
        call_dir, spec, _ = self.workers.read(result["call_id"])
        replacement = self.bin / "replacement"
        replacement.write_text(FAKE_JCODE)
        replacement.chmod(0o700)
        alias.unlink()
        alias.symlink_to(replacement)
        command = self.workers.command(spec, call_dir, None)
        self.assertEqual(command[3], str(self.fake))
        with self.assertRaisesRegex(ValueError, "configuration/executable changed"):
            self.workers.resume(result["call_id"], "continue")

    def test_exact_launch_command_and_isolated_environment(self):
        # A4: the child restores the controller caller's own PYTHONPATH, so the
        # assertion runs with none set, as an interactive controller has.
        saved_path = os.environ.pop("PYTHONPATH", None)
        try:
            result, status = self.started(tools=["read", "write", "edit", "grep", "find", "ls", "bash"])
        finally:
            if saved_path is not None:
                os.environ["PYTHONPATH"] = saved_path
        call_id = result["call_id"]
        scratch = self.workers.scratch(call_id)
        seen = self.seen(call_id)
        prompt = (self.workers.calls / call_id / "prompt.txt").read_text()
        argv = seen["argv"]
        self.assertEqual(argv, [str(self.fake), "run", "--ndjson", "--no-update", "-C", str(self.repo),
                                "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                                "--tools", "read,write,edit,agentgrep,bash", prompt])
        self.assertEqual(status["command"], ["/usr/bin/sandbox-exec", "-f",
                                             str(self.workers.calls / call_id / "sandbox.sb"), *argv])
        env = seen["env"]
        self.assertEqual(env["JCODE_HOME"], str(scratch / "jcode-home"))
        self.assertEqual(env["JCODE_RUNTIME_DIR"], str(scratch / "jcode-runtime"))
        self.assertEqual(env["TMPDIR"], str(scratch / "tmp"))
        self.assertEqual(env["HOME"], str(scratch / "home"))
        self.assertEqual(env["XDG_CONFIG_HOME"], str(scratch / "xdg"))
        self.assertEqual(env["XDG_CACHE_HOME"], str(scratch / "home/.cache"))
        self.assertEqual(env["XDG_DATA_HOME"], str(scratch / "home/.local/share"))
        self.assertEqual(env["CODEX_HOME"], str(scratch / "codex"))
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(scratch / "claude"))
        for switch, value in JCODE_ISOLATION.items():
            self.assertEqual(env.get(switch), value, switch)
        self.assertEqual({key for key in env if key.startswith("JCODE_")},
                         {*(key for key in JCODE_ISOLATION if key.startswith("JCODE_")), "JCODE_HOME", "JCODE_RUNTIME_DIR"})
        self.assertEqual(env["HARNESS_ZAI_KEY"], FAKE_KEY)
        self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost")
        # A6 guard first on PATH (A4: no controller PYTHONPATH or carrier).
        self.assertTrue(env["PATH"].startswith(str(scratch / "bin") + os.pathsep))
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn(PARENT_PYTHONPATH, env)
        self.assertFalse(any(key.startswith(("ORCA_", "PASEO_", "CLAUDECODE", "CLAUDE_CODE_")) for key in env))
        # The child read the pinned config, and the run finished cleanly.
        self.assertEqual(seen["config"], config_toml("https://api.z.ai/api/coding/paas/v4"))
        self.assertTrue(status["complete"])
        self.assertEqual(status["runtime"], "jcode")
        self.assertEqual(self.store.meta("quota_zai", {}).get("source"), "jcode_folder_worker")

    def test_resume_keeps_the_runtime_and_passes_the_session_id(self):
        first, _ = self.started(tools=["read"])
        resumed = self.workers.resume(first["call_id"], "Continue")
        self.assertEqual(resumed["status"], "started", resumed)
        self.assertEqual(resumed["runtime"], "jcode")
        status = self.workers.wait(resumed["call_id"], 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        _, spec, _ = self.workers.read(resumed["call_id"])
        self.assertEqual(spec["worker_runtime"], "jcode")
        argv = self.seen(resumed["call_id"])["argv"]
        self.assertIn("--resume", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-f1")
        # The fresh call keeps the same deterministic pinned config (B3 adds
        # copying the session itself into the new home).
        first_spec = json.loads((self.workers.calls / first["call_id"] / "call.json").read_text())
        self.assertEqual(spec["jcode"]["config_hash"], first_spec["jcode"]["config_hash"])
