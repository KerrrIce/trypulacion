"""Pi headless manager adapter contract."""
import unittest
import tempfile
import json
import os
import shutil
import subprocess
import contextlib
import gc
import io
import warnings
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from agent_harness import runtimes, sandbox as sandbox_module
from agent_harness.config import check_role_fragment, check_effective_roles, check_supervisor, effective_roles
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.sandbox import Boundary
from agent_harness.runtimes.base import ProviderError
from agent_harness.store import Store
from agent_harness.providers import CLIProviders
from agent_harness.runtimes import pi as pi_module
from agent_harness import manager_profile
from agent_harness.engine import Engine
from agent_harness.gate import record_exhaustion
from tests import host_only


class PiManagerTests(unittest.TestCase):
    def test_pi_can_serve_the_manager_role(self):
        self.assertIn("manager", runtimes.get("pi").roles)

    def test_pi_manager_config_is_valid(self):
        check_role_fragment("manager", {"runtime": "pi"})
        cfg = Config(roles={"manager": {"runtime": "pi", "model": "glm-5.3", "effort": "max"}})
        self.assertEqual(effective_roles(cfg)["manager"]["runtime"], "pi")
        self.assertEqual(check_supervisor({"provider": "pi", "model": "glm-5.3", "effort": "max"},
                                          "supervisor")["provider"], "pi")

    def test_pi_manager_rejects_jcode_fallback(self):
        cfg = Config(roles={"manager": {"runtime": "pi", "model": "glm-5.3", "effort": "max",
                                        "fallback": {"runtime": "jcode", "model": "m", "effort": "low"}}})
        with self.assertRaises(ValueError):
            check_effective_roles(effective_roles(cfg))

    def test_pi_manager_profile_resolves_without_claude_or_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True, timeout=10)
            profile = manager_profile.resolve_profile(Config(pi_bin="/usr/bin/true"), host="pi",
                                                      mode="headless", folder=Path(tmp))
            self.assertEqual(profile["host"], "pi")
            self.assertEqual(profile["mcp_servers"], [])

    def test_pi_manager_profile_reports_missing_optional_integrations(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True, timeout=10)
            cfg = Config(pi_bin="/usr/bin/true", integration_mode="superpowers",
                         integration_sources={}, memory_dir=None)
            profile = manager_profile.resolve_profile(cfg, host="pi", mode="headless", folder=Path(tmp))
            self.assertNotIn("superpowers", profile["required_missing"])
            self.assertTrue(any(item["capability"] == "superpowers" and "integration_sources.superpowers" in item["reason"]
                                for item in profile["limitations"]))

    def test_pi_profile_version_probe_uses_neutral_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, scratch = root / "repo", root / "scratch"
            repo.mkdir()
            scratch.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=10)
            observed = root / "cwd"
            secret_seen = root / "secret"
            binary = root / "pi"
            binary.write_text(f'#!/bin/sh\npwd > "{observed}"\n'
                              f'printf "%s" "${{ZAI_API_KEY:-absent}}" > "{secret_seen}"\n'
                              'printf "1.5.0\\n"\n')
            binary.chmod(0o700)
            with mock.patch.dict(os.environ, {"ZAI_API_KEY": "private-key"}):
                profile = manager_profile.resolve_profile(Config(pi_bin=str(binary), scratch_dir=str(scratch)),
                                                          host="pi", mode="headless", folder=repo)
            self.assertEqual(profile["host_cli"]["version"], "1.5.0")
            self.assertNotEqual(Path(observed.read_text().strip()), repo)
            self.assertEqual(secret_seen.read_text(), "absent")

    def test_pi_profile_does_not_claim_interactive_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True, timeout=10)
            with self.assertRaisesRegex(ValueError, "headless"):
                manager_profile.resolve_profile(Config(), host="pi", mode="interactive", folder=Path(tmp))

    def test_pi_manager_and_worker_share_the_zai_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store")
            self.addCleanup(store.db.close)
            cfg = Config()
            record_exhaustion(store, cfg, "pi", ProviderError("limit", exhausted=True, reset_at=500), 1)
            self.assertEqual(store.meta("quota_zai")["blocked_until"], 500)
            engine = Engine(cfg, store, None, None, clock=lambda: 1)
            self.assertEqual(engine.ready("pi"), 500)
            self.assertEqual(engine.ready("zai"), 500)
            job = {"supervisor": {"provider": "pi"}, "failover": {"provider": "codex"}}
            self.assertEqual(engine.pick(job), {"provider": "codex"})

    def test_unqualified_pi_is_refused_before_intake_greeting(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store")
            self.addCleanup(store.db.close)
            providers = mock.Mock()
            engine = Engine(Config(pi_bin="/usr/bin/true"), store, providers, None)
            with self.assertRaisesRegex(ProviderError, "doctor --sandbox --runtime pi"):
                engine.validate_supervisors([{"provider": "pi", "model": "glm-5.3", "effort": "max"}])
            providers.greet_for_quota.assert_not_called()

    def test_pi_intake_greeting_uses_the_qualified_tool_free_manager_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "store")
            self.addCleanup(store.db.close)
            provider = CLIProviders(Config(), store)
            with mock.patch.object(provider, "invoke", return_value="hello") as invoke:
                self.assertEqual(provider.greet_for_quota("pi", "glm-5.3", "high", root), "hello")
            self.assertEqual(invoke.call_args.args[:2], ("pi", "manager"))
            self.assertTrue(invoke.call_args.kwargs["_pi_repair"])
            self.assertEqual(invoke.call_args.kwargs["boundary"].scratch, root)

    def test_pi_quota_metadata_is_reported_as_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store")
            self.addCleanup(store.db.close)
            with self.assertRaisesRegex(ProviderError, "quota metadata"):
                CLIProviders(Config(), store).quota("pi")

    def test_offline_probe_rejects_an_unconfined_launch(self):
        from agent_harness import pi_probe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "pi"
            shutil.copy(Path(__file__).parent / "fixtures" / "fake_pi_manager.py", fake)
            fake.chmod(0o700)
            shim = root / "sandbox"
            shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            shim.chmod(0o700)
            store = Store(root / "store")
            self.addCleanup(store.db.close)
            with mock.patch.object(pi_module, "SANDBOX_EXEC", str(shim)), \
                    mock.patch.dict(os.environ, {"ZAI_API_KEY": "private", "ANTHROPIC_API_KEY": "private"}):
                result = pi_probe.pi_manager_probe(Config(pi_bin=str(fake)), store, root / "doctor", timeout=30)
            self.assertFalse(result["ok"])
            self.assertFalse(result["checks"]["outside_not_written"])
            self.assertTrue(result["checks"]["local_requests"])
            self.assertFalse(store.meta("pi_manager_probe")["ok"])
            seen = json.loads((Path(result["evidence"]) / "scratch" / "probe-environment.json").read_text())
            self.assertNotIn("ZAI_API_KEY", seen)
            self.assertNotIn("ANTHROPIC_API_KEY", seen)
            self.assertIn("127.0.0.1", seen["NO_PROXY"])
            models = json.loads((Path(seen["PI_CODING_AGENT_DIR"]) / "models.json").read_text())
            self.assertEqual(set(models["providers"]), {"pi-probe"})

    def test_pi_version_probe_does_not_inherit_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            observed = root / "seen"
            binary = root / "pi"
            binary.write_text("#!/usr/bin/env python3\nimport os\nfrom pathlib import Path\n"
                              f"Path({str(observed)!r}).write_text(os.environ.get('ZAI_API_KEY', 'absent'))\n"
                              "print('1.5.0')\n")
            binary.chmod(0o700)
            with mock.patch.dict(os.environ, {"ZAI_API_KEY": "private-key"}):
                self.assertEqual(pi_module.pi_version(str(binary)), "1.5.0")
            self.assertEqual(observed.read_text(), "absent")

    def test_probe_stores_a_passing_result_on_the_outer_host(self):
        host_only.skip_unless_outer_host(self, why="Pi manager probe needs real Seatbelt")
        from agent_harness import pi_probe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "pi"
            shutil.copy(Path(__file__).parent / "fixtures" / "fake_pi_manager.py", fake)
            fake.chmod(0o700)
            store = Store(root / "store")
            self.addCleanup(store.db.close)
            result = pi_probe.pi_manager_probe(Config(pi_bin=str(fake)), store, root / "doctor", timeout=30)
            self.assertTrue(result["ok"], result)
            self.assertEqual(store.meta("pi_manager_probe")["version"], "1.5.0")
            self.assertIsNone(runtimes.get("pi").launch_gate(Config(pi_bin=str(fake)), store))

    def test_doctor_can_run_pi_manager_probe_explicitly(self):
        from agent_harness import cli
        from agent_harness.worker import WorkerCalls
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            Config(pi_bin="/usr/bin/true", codex_bin="/usr/bin/true", claude_bin="/usr/bin/true").save(home / "config.json")
            output = io.StringIO()
            with warnings.catch_warnings(), contextlib.chdir(root), contextlib.redirect_stdout(output), \
                    mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                    mock.patch.object(cli, "pi_manager_probe", return_value={"ok": True, "version": "1.5.0"}) as probe:
                warnings.simplefilter("ignore", ResourceWarning)
                cli.main(["--home", str(home), "doctor", "--sandbox", "--runtime", "pi"])
                gc.collect()
            self.assertTrue(json.loads(output.getvalue())["sandbox"]["pi_manager"]["ok"])
            probe.assert_called_once()

    def test_manager_launch_uses_seatbelt_and_cli_json_mode(self):
        runtime = runtimes.get("pi")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            boundary = Boundary(root / "repo", root / "scratch")
            profile = root / "manager.sb"
            with mock.patch.object(sandbox_module, "host_private_paths", return_value=[]):
                runtime.launch_profile(profile, boundary)
            command = runtime.manager_launch(Config(pi_bin="/fake/pi"), "glm-5.3", "high",
                                             boundary, root / "out", root / "schema", profile)
            self.assertEqual(command, ["/usr/bin/sandbox-exec", "-f", str(profile), "/fake/pi",
                                       "--provider", "zai", "--model", "glm-5.3", "--thinking", "high",
                                       "--mode", "json", "--print", "--session-dir",
                                       str(boundary.scratch / "pi-manager-sessions" / root.name),
                                       "--session-id", root.name, "--no-extensions",
                                       "--no-mcp", "--no-skills", "--no-prompt-templates", "--no-themes",
                                       "--no-context-files", "--no-approve", "--tools",
                                       "read,bash,edit,write,grep,find,ls"])
            folder, scratch = (str((root / name).resolve()) for name in ("repo", "scratch"))
            self.assertEqual(profile.read_text(),
                             '(version 1)\n(allow default)\n(deny file-write*)\n'
                             f'(allow file-write* (subpath "{folder}") (subpath "{scratch}") '
                             '(literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") '
                             '(literal "/dev/dtracehelper") (regex #"^/dev/fd/") '
                             '(regex #"^/dev/ttys"))\n'
                             f'(allow file-write* (subpath "{scratch}"))\n')

    def test_manager_refuses_without_a_version_matched_probe(self):
        runtime = runtimes.get("pi")
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store")
            self.addCleanup(store.db.close)
            with self.assertRaisesRegex(ProviderError, "doctor --sandbox --runtime pi"):
                runtime.launch_gate(Config(pi_bin="/usr/bin/true"), store)

    def test_manager_gate_requires_the_installed_pi_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "pi"
            binary.write_text("#!/bin/sh\nprintf '1.5.0\\n'\n")
            binary.chmod(0o700)
            store = Store(root / "store")
            self.addCleanup(store.db.close)
            cfg = Config(pi_bin=str(binary))
            store.set_meta("pi_manager_probe", {"ok": True, "version": "1.4.0"})
            with self.assertRaises(ProviderError):
                runtimes.get("pi").launch_gate(cfg, store)
            store.set_meta("pi_manager_probe", {"ok": True, "version": "1.5.0"})
            self.assertIsNone(runtimes.get("pi").launch_gate(cfg, store))

    def test_manager_reads_final_pi_event_and_classifies_errors(self):
        runtime = runtimes.get("pi")
        providers = SimpleNamespace(cfg=Config())
        def stream(message):
            return json.dumps({"type": "agent_end", "messages": [message]}) + "\n"
        message = {"role": "assistant", "provider": "zai", "model": "glm-5.3",
                   "stopReason": "stop", "content": [{"type": "text", "text": '{"ok":true}'}]}
        args = (providers, stream(message), "", 0, "manager", None, None)
        self.assertEqual(runtime.manager_read(*args, model="glm-5.3"), '{"ok":true}')
        message["content"][0]["text"] = '```json\n{"ok":true}\n```'
        self.assertEqual(runtime.manager_read(providers, stream(message), "", 0, "manager", None, None,
                                              model="glm-5.3"), '```json\n{"ok":true}\n```')
        message.update(stopReason="error", errorMessage="connection reset")
        with self.assertRaises(ProviderError) as transient:
            runtime.manager_read(providers, stream(message), "", 0, "manager", None, None,
                                 model="glm-5.3")
        self.assertTrue(transient.exception.transient)
        message["errorMessage"] = '{"code":"1310","message":"will reset at 2026-12-01 00:00:00"}'
        with self.assertRaises(ProviderError) as drained:
            runtime.manager_read(providers, stream(message), "", 0, "manager", None, None,
                                 model="glm-5.3")
        self.assertTrue(drained.exception.exhausted)
        self.assertIsNotNone(drained.exception.reset_at)

    def test_invoke_repairs_one_invalid_manager_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch = root / "scratch"
            scratch.mkdir()
            fake = root / "pi"
            shutil.copy(Path(__file__).parent / "fixtures" / "fake_pi_manager.py", fake)
            fake.chmod(0o700)
            shim = root / "sandbox"
            shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
            shim.chmod(0o700)
            cfg = Config(pi_bin=str(fake))
            store = Store(root / "store")
            self.addCleanup(store.db.close)
            store.set_meta("pi_manager_probe", {"ok": True, "version": "1.5.0"})
            provider = CLIProviders(cfg, store)
            schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
            with mock.patch.object(pi_module, "SANDBOX_EXEC", str(shim)), \
                    mock.patch.dict(os.environ, {"FAKE_PI_RESPONSES": '["not json", "{\\"ok\\":true}"]',
                                                 "ORCA_AGENT_HOOK_SOCKET": "private",
                                                 "PI_CODING_AGENT_DIR": str(root / "empty-config")}):
                result = provider.invoke("pi", "manager", "high", "manage", root,
                                         schema=schema, model="glm-5.3",
                                         boundary=Boundary(root, scratch))
            self.assertEqual(json.loads(result), {"ok": True})
            calls = [json.loads(line) for line in (scratch / "fake-pi-manager-calls.jsonl").read_text().splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertIn("not json", calls[1]["prompt"])
            self.assertIn("--no-tools", calls[1]["argv"])
            for flag in ("--session-id", "--session-dir"):
                self.assertEqual(calls[0]["argv"][calls[0]["argv"].index(flag) + 1],
                                 calls[1]["argv"][calls[1]["argv"].index(flag) + 1])
            for call in calls:
                self.assertEqual(call["env"]["TMPDIR"], str(scratch) + "/")
                self.assertIsNone(call["env"]["ORCA_AGENT_HOOK_SOCKET"])
                config = Path(call["env"]["PI_CODING_AGENT_DIR"])
                self.assertEqual(config.parent, scratch)
                self.assertFalse(config.exists())

            log = scratch / "fake-pi-manager-calls.jsonl"
            log.unlink()
            fenced = '```json\n{"ok":true}\n```'
            with mock.patch.object(pi_module, "SANDBOX_EXEC", str(shim)), \
                    mock.patch.dict(os.environ, {"FAKE_PI_RESPONSES": json.dumps([fenced]),
                                                 "PI_CODING_AGENT_DIR": str(root / "empty-config")}):
                answer = provider.invoke("pi", "manager", "high", "manage", root,
                                         schema=schema, model="glm-5.3",
                                         boundary=Boundary(root, scratch))
            self.assertEqual(answer, fenced)
            self.assertEqual(len(log.read_text().splitlines()), 1)

            log.unlink()
            with mock.patch.object(pi_module, "SANDBOX_EXEC", str(shim)), \
                    mock.patch.dict(os.environ, {"FAKE_PI_RESPONSES": json.dumps(["bad", "still bad"]),
                                                 "PI_CODING_AGENT_DIR": str(root / "empty-config")}):
                with self.assertRaisesRegex(ProviderError, "invalid report after repair"):
                    provider.invoke("pi", "manager", "high", "manage", root,
                                    schema=schema, model="glm-5.3", boundary=Boundary(root, scratch))
            self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_fake_cli_manager_errors_are_typed(self):
        cases = [('{"code":"1310","message":"will reset at 2026-12-01 00:00:00"}', "exhausted"),
                 ("connection reset", "transient"), ("bad credentials", "failed")]
        for error, kind in cases:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scratch = root / "scratch"
                scratch.mkdir()
                fake = root / "pi"
                shutil.copy(Path(__file__).parent / "fixtures" / "fake_pi_manager.py", fake)
                fake.chmod(0o700)
                shim = root / "sandbox"
                shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
                shim.chmod(0o700)
                store = Store(root / "store")
                try:
                    store.set_meta("pi_manager_probe", {"ok": True, "version": "1.5.0"})
                    provider = CLIProviders(Config(pi_bin=str(fake)), store)
                    with mock.patch.object(pi_module, "SANDBOX_EXEC", str(shim)), \
                            mock.patch.dict(os.environ, {"FAKE_PI_ERROR": error,
                                                         "PI_CODING_AGENT_DIR": str(root / "empty")}):
                        with self.assertRaises(ProviderError) as caught:
                            provider.invoke("pi", "manager", "high", "manage", root,
                                            model="glm-5.3", boundary=Boundary(root, scratch))
                    self.assertEqual(caught.exception.exhausted, kind == "exhausted")
                    self.assertEqual(caught.exception.transient, kind == "transient")
                    if kind == "exhausted":
                        self.assertIsNotNone(caught.exception.reset_at)
                finally:
                    store.db.close()
