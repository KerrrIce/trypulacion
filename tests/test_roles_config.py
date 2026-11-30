"""Item 8b (NEXT_UPDATE_PLAN): roles in the profile, and the two
configuration files (spec: .docs/specs/next-update-item8b-roles-config.md).

The `roles` section names the manager, the worker and the reviewer with a
runtime each; the old keys (`supervisor`, `failover`, `worker_*`,
`worker_runtime`, `review_backend`, `ocr_*`) are still read and mapped, a
`roles` key wins per key, and with no `roles` section the effective roles are
exactly today's setup. A project may add `<project>/.trypulacion/config.json`
setting only `roles`; a command-line flag beats it, it beats the global file,
and the global file beats the built-in defaults. `config show` names the source
of every value, each call records the roles it resolved, and a resumed call
keeps its recorded runtime, model and effort.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli
from agent_harness import worker as worker_module
from agent_harness.config import Config as DefaultConfig, effective_roles
from tests.profile_fixtures import LegacyConfig as Config, explicit_profile
from agent_harness.contract import MANAGER
from agent_harness.folder import Folder
from agent_harness.sandbox import seatbelt_profile
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_harness import HarnessTestCase
from test_report_recovery import AnswerProcess, RepairTestCase, ScriptedPi, report_text
from test_worker import FolderTestCase, git

#: Today's exact effective roles for a default profile, every field: the
#: golden comparison the spec asks for (no `roles` key changes nothing).
GOLDEN_DEFAULT_ROLES = {
    "manager": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "xhigh",
                "fallback": {"runtime": "codex", "model": "gpt-6-sol", "effort": "high"}},
    "worker": {"runtime": "pi", "provider": "zai", "model": "glm-5.3", "effort": "max",
               "fallback": None},
    "reviewer": {"runtime": "pi", "model": "glm-5.3", "effort": "max"},
}

#: The worker identity paragraph the manager prompt carries for the default
#: profile (item 4b: the fixed default setup described with the optional
#: fallback a profile may configure; a configured worker replaces the whole
#: paragraph with its own).
GOLDEN_DEFAULT_WORKER_IDENTITY = (
    "The worker is the configured worker, with an optional fallback: worker_runtime\n"
    '\"pi" runs glm-5.3 through Pi at max thinking; worker_runtime\n'
    '\"jcode" runs glm-5.3-flash through the jcode CLI at max thinking — both on the\n'
    "one Z.ai account. While that account is drained, a configured\n"
    "roles.worker.fallback on another account takes new calls; a resume keeps the\n"
    "runtime its call recorded.")


def write_config(directory, **fields):
    """A global config.json in `directory`, with `fields` over the defaults."""
    path = Path(directory) / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = json.loads(json.dumps(Config().__dict__))
    document["review_backend"] = "pi"
    document.update(fields)
    path.write_text(json.dumps(document, indent=2))
    return path


class DetectedDefaultTests(unittest.TestCase):
    def test_legacy_profile_config_show_preserves_all_resolved_identities(self):
        import argparse
        import os
        fallback = {"runtime": "codex", "model": "gpt-6.1-terra", "effort": "high"}
        profile = {"supervisor": {"provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                   "failover": {"provider": "codex", "model": "gpt-6-sol", "effort": "high"},
                   "worker_provider": "zai", "worker_model": "glm-5.4", "worker_effort": "max",
                   "wake_probe_provider": "zai", "wake_probe_model": "glm-5.4", "wake_probe_effort": "low",
                   "review_backend": "ocr", "ocr_model": "glm-5.4",
                   "roles": {"worker": {"fallback": fallback}, "reviewer": {"fallback": fallback}}}
        expected = {"manager": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "xhigh",
                                "fallback": {"runtime": "codex", "model": "gpt-6-sol", "effort": "high"}},
                    "worker": {"runtime": "pi", "provider": "zai", "model": "glm-5.4", "effort": "max", "fallback": fallback},
                    "reviewer": {"runtime": "ocr", "model": "glm-5.4", "effort": "high", "fallback": fallback}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.json"
            path.write_text(json.dumps(profile))
            binary = root / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                cfg = DefaultConfig.load(path)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    cli.config_show_command(argparse.Namespace(folder=root), cfg, root)
            shown = json.loads(output.getvalue())["roles"]
            self.assertEqual({role: {key: field["value"] for key, field in fields.items()}
                              for role, fields in shown.items()}, expected)

    def test_legacy_worker_fields_imply_pi_and_legacy_defaults(self):
        import os
        for field, value in (("worker_provider", "zai"), ("worker_model", "custom-model"),
                             ("worker_effort", "high")):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "claude").write_text("#!/bin/sh\nexit 0\n")
                (root / "claude").chmod(0o755)
                path = root / "config.json"
                path.write_text(json.dumps({field: value}))
                with mock.patch.dict(os.environ, {"PATH": str(root)}):
                    worker = effective_roles(DefaultConfig.load(path))["worker"]
                self.assertEqual(worker["runtime"], "pi")
                self.assertEqual(worker["model"], value if field == "worker_model" else "glm-5.3")
                self.assertEqual(worker["effort"], value if field == "worker_effort" else "max")
                from agent_harness.config import wake_greeting
                with mock.patch.dict(os.environ, {"PATH": str(root)}):
                    self.assertEqual(wake_greeting(DefaultConfig.load(path))["model"], worker["model"])
                    from agent_harness.config import worker_runtime_identities
                    self.assertEqual(worker_runtime_identities(DefaultConfig.load(path))["pi"],
                                     {"model": worker["model"], "effort": worker["effort"]})

    def test_invalid_legacy_worker_provider_is_rejected_at_load(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"worker_provider": "other"}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}), self.assertRaisesRegex(ValueError, "worker.provider"):
                DefaultConfig.load(path)

    def test_explicit_null_legacy_backend_and_ocr_model_are_rejected(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            for key in ("review_backend", "ocr_model"):
                with self.subTest(key=key):
                    path.write_text(json.dumps({key: None}))
                    with mock.patch.dict(os.environ, {"PATH": str(root)}), self.assertRaises(ValueError):
                        DefaultConfig.load(path)

    def test_legacy_ocr_model_alone_selects_ocr(self):
        import os
        from agent_harness.config import ocr_reviewer_identity, review_backend_of
        from agent_harness.plugins import resolve_plugins
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"ocr_model": "custom-ocr"}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                cfg = DefaultConfig.load(path)
                self.assertEqual(effective_roles(cfg)["reviewer"],
                                 {"runtime": "ocr", "model": "custom-ocr", "effort": "high"})
                self.assertEqual(review_backend_of(cfg), "ocr")
                self.assertTrue(resolve_plugins(cfg)["ocr"]["enabled"])
                self.assertEqual(ocr_reviewer_identity(cfg)["model"], "custom-ocr")

    def test_legacy_ocr_effort_alone_uses_legacy_model(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"ocr_effort": "low"}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                self.assertEqual(effective_roles(DefaultConfig.load(path))["reviewer"],
                                 {"runtime": "ocr", "model": "glm-5.3", "effort": "low"})

    def test_direct_legacy_identity_values_are_resolved(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                roles = effective_roles(DefaultConfig(worker_model="direct-worker", ocr_model="direct-ocr"))
            self.assertEqual((roles["worker"]["runtime"], roles["worker"]["model"], roles["worker"]["effort"]),
                             ("pi", "direct-worker", "max"))
            self.assertEqual(roles["reviewer"], {"runtime": "ocr", "model": "direct-ocr", "effort": "high"})

    def test_project_identity_fields_use_legacy_defaults(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "codex").write_text("#!/bin/sh\nexit 0\n")
            (root / "codex").chmod(0o755)
            project = root / ".trypulacion" / "config.json"
            project.parent.mkdir()
            project.write_text(json.dumps({"roles": {"worker": {"model": "custom-worker"},
                                                    "manager": {"effort": "high"}}}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                roles = effective_roles(DefaultConfig(), project_root=root)
            self.assertEqual((roles["worker"]["runtime"], roles["worker"]["model"], roles["worker"]["effort"]),
                             ("pi", "custom-worker", "max"))
            self.assertEqual((roles["manager"]["runtime"], roles["manager"]["model"], roles["manager"]["effort"]),
                             ("claude", "claude-opus-5-5", "high"))

    def test_partial_reviewer_identity_uses_legacy_defaults(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "codex").write_text("#!/bin/sh\nexit 0\n")
            (root / "codex").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"roles": {"reviewer": {"model": "review-model"}}}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                roles = effective_roles(DefaultConfig.load(path))
            self.assertEqual(roles["worker"]["runtime"], "codex")
            self.assertEqual(roles["reviewer"], {"runtime": "pi", "model": "review-model", "effort": "max"})

    def test_legacy_jcode_wake_probe_keeps_the_pi_model(self):
        import os
        from agent_harness.config import wake_greeting
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"worker_runtime": "jcode", "wake_probe_provider": "zai",
                                        "wake_probe_model": "glm-5.3"}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                greeting = wake_greeting(DefaultConfig.load(path))
            self.assertEqual((greeting["provider"], greeting["model"]), ("zai", "glm-5.3"))

    def test_legacy_failover_alone_keeps_detected_manager(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"failover": {"provider": "codex", "model": "fallback", "effort": "high"}}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                manager = effective_roles(DefaultConfig.load(path))["manager"]
            self.assertEqual(manager, {"runtime": "claude", "model": None, "effort": None,
                                       "fallback": {"runtime": "codex", "model": "fallback", "effort": "high"}})

    def test_manager_role_fallback_alone_keeps_detected_manager(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude").write_text("#!/bin/sh\nexit 0\n")
            (root / "claude").chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"roles": {"manager": {"fallback": {
                "runtime": "codex", "model": "fallback", "effort": "high"}}}}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                manager = effective_roles(DefaultConfig.load(path))["manager"]
            self.assertEqual(manager["runtime"], "claude")
            self.assertEqual((manager["model"], manager["effort"]), (None, None))

    def test_fallback_only_does_not_configure_any_primary(self):
        import os
        fallback = {"runtime": "codex", "model": "fallback", "effort": "high"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            for role in ("manager", "worker", "reviewer"):
                for value in (None, fallback):
                    for layer in ("global", "project", "flag"):
                        with self.subTest(role=role, value=value, layer=layer):
                            path = root / "config.json"
                            project = root / ".trypulacion" / "config.json"
                            project.parent.mkdir(exist_ok=True)
                            project.unlink(missing_ok=True)
                            fragment = {role: {"fallback": value}}
                            path.write_text(json.dumps({"roles": fragment} if layer == "global" else {}))
                            if layer == "project":
                                project.write_text(json.dumps({"roles": fragment}))
                            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                                cfg = DefaultConfig.load(path)
                                roles = effective_roles(cfg, project_root=root,
                                                        overrides=fragment if layer == "flag" else None)
                            for entry in roles.values():
                                self.assertEqual((entry["runtime"], entry["model"], entry["effort"]),
                                                 ("claude", None, None))
                            self.assertEqual(roles[role].get("fallback"), value)

    def test_null_legacy_failover_keeps_detected_manager(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"failover": None}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                manager = effective_roles(DefaultConfig.load(path))["manager"]
            self.assertEqual(manager, {"runtime": "claude", "model": None, "effort": None, "fallback": None})


    def test_enabling_ocr_plugin_alone_does_not_select_it_as_reviewer(self):
        from agent_harness.config import review_backend_of
        cfg = DefaultConfig(plugins={"ocr": {"enabled": True}})
        self.assertEqual(review_backend_of(cfg), "pi")

    def test_manager_prompt_names_cli_default_identity(self):
        from agent_harness.contract import manager_worker_identity
        text = manager_worker_identity({"runtime": "codex", "provider": "zai", "model": None, "effort": None})
        self.assertIn("CLI default", text)
        self.assertNotIn("None", text)
        self.assertNotIn("through zai", text)
        text = manager_worker_identity({"runtime": "pi", "provider": "zai", "model": None, "effort": None})
        self.assertNotIn("through zai", text)

    def test_job_summary_labels_cli_defaults(self):
        from agent_harness.headless import job_summary
        job = {"id": "job", "status": "queued", "phase": "plan", "stage_index": 0,
               "stages": [], "folder": "/tmp", "supervisor": {"provider": "codex", "model": None, "effort": None}}
        summary = job_summary(job, DefaultConfig())
        self.assertEqual(summary["supervisor"], "codex/CLI default@CLI default")

    def test_unconfigured_metadata_probe_uses_cli_defaults(self):
        cfg = DefaultConfig()
        self.assertIsNone(cfg.claude_metadata_probe_model)
        self.assertIsNone(cfg.claude_metadata_probe_effort)

    def test_ocr_requires_a_configured_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            cfg = DefaultConfig(claude_bin=str(binary), roles={"reviewer": {"runtime": "ocr"}})
            with self.assertRaisesRegex(ValueError, "reviewer.model"):
                effective_roles(cfg)

    def test_no_installed_cli_gives_actionable_error(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(os.environ, {"PATH": directory}, clear=True):
                with self.assertRaisesRegex(ValueError, "install one of: claude, codex, pi, jcode"):
                    effective_roles(DefaultConfig())

    def test_profile_can_load_before_any_cli_is_installed(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(os.environ, {"PATH": directory}, clear=True):
                cfg = DefaultConfig.load(Path(directory) / "missing.json")
            self.assertIsNone(cfg.worker_model)

    def test_jcode_without_pi_skips_the_wake_probe(self):
        import os
        from agent_harness.config import wake_greeting
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "jcode"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": directory}, clear=True):
                greeting = wake_greeting(DefaultConfig())
            self.assertIn("skip", greeting)
            self.assertIn("Pi", greeting["skip"])

    def test_saved_default_profile_loads_without_pinning_models(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            path = root / "config.json"
            DefaultConfig().save(path)
            with mock.patch.dict(os.environ, {"PATH": str(root)}, clear=True):
                roles = effective_roles(DefaultConfig.load(path))
            self.assertIsNone(roles["manager"]["model"])
            self.assertIsNone(roles["worker"]["model"])
            self.assertEqual(roles["reviewer"]["runtime"], "claude")

    def test_save_keeps_an_explicit_default_model_probe_account(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "codex"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            path = root / "config.json"
            path.write_text(json.dumps({"wake_probe_provider": "codex"}))
            with mock.patch.dict(os.environ, {"PATH": str(root)}):
                cfg = DefaultConfig.load(path)
                cfg.save(path)
            self.assertEqual(json.loads(path.read_text())["wake_probe_provider"], "codex")

    def test_default_cli_launches_omit_model_and_effort(self):
        from agent_harness.runtimes import claude, codex, pi
        cfg = DefaultConfig()
        commands = [claude.greeting_command(cfg, None, None, Path('/tmp'), Path('/tmp/out'), None),
                    claude.worker_command(cfg, None, None, ['read']),
                    codex.greeting_command(cfg, None, None, Path('/tmp'), Path('/tmp/out'), None),
                    codex.worker_command(cfg, None, None, Path('/tmp'), '{}'),
                    pi.pi_command(cfg, 'worker', None, Path('/tmp'), None, None, None)]
        for command in commands:
            self.assertNotIn('--model', command)
            self.assertNotIn('--effort', command)
            self.assertNotIn('--thinking', command)
            self.assertFalse(any('model_reasoning_effort=' in arg for arg in command))

    def test_pi_default_does_not_inherit_another_role_model(self):
        from agent_harness.runtimes import pi
        command = pi.pi_command(DefaultConfig(worker_model="other-model"), "worker", None,
                                Path('/tmp'), None, None, None)
        self.assertNotIn('--model', command)
        self.assertNotIn('--provider', command)

    def test_manager_default_launches_omit_model_and_effort(self):
        from types import SimpleNamespace
        from agent_harness.runtimes import claude, codex, pi
        cfg = DefaultConfig()
        boundary = SimpleNamespace(folder=Path('/tmp'), scratch=Path('/tmp'),
                                   roots=[Path('/tmp')], codex_filesystem=lambda: '{}')
        output = Path('/tmp/call/output')
        commands = [claude.manager_command(cfg, None, None, boundary, output, None, Path('/tmp/profile')),
                    codex.manager_command(cfg, None, None, boundary, output, None, Path('/tmp/profile')),
                    pi.PiRuntime().manager_launch(cfg, None, None, boundary, output, None, Path('/tmp/profile'))]
        for command in commands:
            self.assertNotIn('--model', command)
            self.assertNotIn('--effort', command)
            self.assertNotIn('--thinking', command)
            self.assertFalse(any('model_reasoning_effort=' in arg for arg in command))

    def test_unconfigured_roles_follow_first_installed_runtime(self):
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.dict(os.environ, {"PATH": str(root)}, clear=True):
                for binary in ("jcode", "pi", "codex", "claude"):
                    executable = root / binary
                    executable.write_text("#!/bin/sh\nexit 0\n")
                    executable.chmod(0o755)
                    roles = effective_roles(DefaultConfig.load(root / "missing.json"))
                    for role in ("manager", "worker", "reviewer"):
                        self.assertEqual(roles[role]["runtime"], binary)
                        expected = ("glm-5.3-flash", "max") if binary == "jcode" else (None, None)
                        self.assertEqual((roles[role]["model"], roles[role]["effort"]), expected)
                    self.assertIsNone(roles["manager"]["fallback"])
                    self.assertIsNone(roles["worker"]["fallback"])

    def test_unconfigured_reviewer_inherits_explicit_worker_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"roles": {"worker": {"runtime": "codex", "model": "example-model", "effort": "high"}, "manager": {"runtime": "claude", "model": "manager-model", "effort": "high"}}}))
            roles = effective_roles(DefaultConfig.load(path))
            self.assertEqual({key: roles["reviewer"][key] for key in ("runtime", "model", "effort")},
                             {"runtime": "codex", "model": "example-model", "effort": "high"})

    def test_legacy_explicit_pi_reviewer_keeps_its_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"supervisor": {"provider": "claude", "model": "manager-model", "effort": "high"},
                                        "worker_model": "pi-model", "worker_effort": "max",
                                        "review_backend": "pi", "roles": {"worker": {"runtime": "codex", "model": "codex-model", "effort": "high"}}}))
            roles = effective_roles(DefaultConfig.load(path))
            self.assertEqual(roles["reviewer"], {"runtime": "pi", "model": "pi-model", "effort": "max"})

    def test_supervisor_flag_can_select_cli_defaults(self):
        from agent_harness.headless import chosen_supervisor
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "claude"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            cfg = DefaultConfig(claude_bin=str(binary))
            self.assertEqual(chosen_supervisor(cfg, "claude", None, None),
                             {"provider": "claude", "model": None, "effort": None})


class RolesGoldenTests(unittest.TestCase):
    """No `roles` key: the effective roles equal today's values for every field."""

    def test_reviewer_fallback_is_validated_and_resolved(self):
        fallback = {"runtime": "codex", "model": "gpt-test", "effort": "high"}
        with tempfile.TemporaryDirectory() as home:
            cfg = Config.load(write_config(home, roles={"reviewer": {"fallback": fallback}}))
            self.assertEqual(effective_roles(cfg)["reviewer"]["fallback"], fallback)
            with self.assertRaisesRegex(ValueError, "reviewer.fallback.*different account"):
                Config.load(write_config(home, roles={"reviewer": {"fallback":
                    {"runtime": "jcode", "model": "glm", "effort": "max"}}}))

    def test_a_default_profile_resolves_to_today_exact_roles(self):
        from agent_harness.config import effective_roles
        self.assertEqual(effective_roles(Config()), GOLDEN_DEFAULT_ROLES)

    def test_the_wake_greeting_targets_the_default_worker(self):
        from agent_harness.config import wake_greeting
        self.assertEqual(wake_greeting(Config()),
                         {"provider": "zai", "model": "glm-5.3", "effort": "low"})

    def test_the_ocr_backend_maps_the_reviewer_role(self):
        from agent_harness.config import effective_roles
        roles = effective_roles(Config(review_backend="ocr", ocr_model="glm-4.7", ocr_effort="medium"))
        self.assertEqual(roles["reviewer"], {"runtime": "ocr", "model": "glm-4.7", "effort": "medium"})
        # Everything else keeps today's values.
        self.assertEqual(roles["worker"], GOLDEN_DEFAULT_ROLES["worker"])

    def test_a_jcode_default_keeps_the_pinned_worker_and_reviewer_identity(self):
        from agent_harness.config import effective_roles, worker_runtime_identities
        roles = effective_roles(Config(worker_runtime="jcode", review_backend=None, ocr_model=None))
        self.assertEqual(roles["worker"], {"runtime": "jcode", "provider": "zai",
                                           "model": "glm-5.3-flash", "effort": "max",
                                           "fallback": None})
        self.assertEqual(roles["reviewer"], {"runtime": "jcode", "model": "glm-5.3-flash",
                                             "effort": "max"})
        identities = worker_runtime_identities(Config())
        self.assertEqual(identities, {"pi": {"model": "glm-5.3", "effort": "max"},
                                      "jcode": {"model": "glm-5.3-flash", "effort": "max"}})


class RolesMappingTests(unittest.TestCase):
    """Old keys map into the roles; a `roles` key wins per key."""

    def resolve(self, **fields):
        from agent_harness.config import effective_roles
        with tempfile.TemporaryDirectory() as home:
            return effective_roles(Config.load(write_config(home, **fields)))

    def test_supervisor_and_failover_map_to_the_manager_role(self):
        roles = self.resolve(supervisor={"provider": "codex", "model": "gpt-6-sol", "effort": "high"},
                             failover={"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"})
        self.assertEqual(roles["manager"],
                         {"runtime": "codex", "model": "gpt-6-sol", "effort": "high",
                          "fallback": {"runtime": "claude", "model": "claude-haiku-5-5",
                                       "effort": "low"}})
        self.assertEqual(effective_failover(roles),
                         {"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"})

    def test_worker_keys_map_to_the_worker_role(self):
        roles = self.resolve(worker_model="glm-4.7", wake_probe_model="glm-4.7", worker_effort="high")
        self.assertEqual(roles["worker"]["model"], "glm-4.7")
        self.assertEqual(roles["worker"]["effort"], "high")
        self.assertEqual(roles["worker"]["runtime"], "pi")

    def test_roles_win_per_key_over_the_old_keys(self):
        roles = self.resolve(supervisor={"provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                             worker_model="glm-5.3", wake_probe_model="glm-4.7",
                             roles={"worker": {"model": "glm-4.7"},
                                    "manager": {"effort": "high"},
                                    "reviewer": {"model": "glm-4.7"}})
        # The roles section wins per key; every other key keeps its old value.
        self.assertEqual(roles["worker"]["model"], "glm-4.7")
        self.assertEqual(roles["worker"]["runtime"], "pi")
        self.assertEqual(roles["manager"]["effort"], "high")
        self.assertEqual(roles["manager"]["model"], "claude-opus-5-5")
        self.assertEqual(roles["manager"]["runtime"], "claude")
        self.assertEqual(roles["reviewer"]["model"], "glm-4.7")
        self.assertEqual(roles["reviewer"]["runtime"], "pi")

    def test_an_explicit_null_manager_fallback_beats_a_failover_key(self):
        roles = self.resolve(supervisor={"provider": "codex", "model": "gpt-6-sol", "effort": "high"},
                             failover={"provider": "claude", "model": "claude-haiku-5-5", "effort": "low"},
                             roles={"manager": {"fallback": None}})
        self.assertIsNone(roles["manager"]["fallback"])
        self.assertIsNone(effective_failover(roles))


def effective_failover(roles):
    from agent_harness.config import supervisor_specs
    return supervisor_specs(None, roles)[1]


class RolesValidationTests(unittest.TestCase):
    """Every refusal names the key; the fixed-worker check is gone."""

    def load(self, **fields):
        with tempfile.TemporaryDirectory() as home:
            return Config.load(write_config(home, **fields))

    def test_the_worker_is_the_users_choice_like_a_supervisor(self):
        # The fixed-worker check went (item 8b): any non-empty model id and a
        # valid effort are accepted, like check_supervisor.
        cfg = self.load(worker_model="glm-4.7", wake_probe_model="glm-4.7", worker_effort="high")
        self.assertEqual(cfg.worker_model, "glm-4.7")
        self.assertEqual(cfg.worker_effort, "high")
        cfg = self.load(worker_model="glm-5.3-flash", wake_probe_model="glm-5.3-flash")
        self.assertEqual(cfg.worker_model, "glm-5.3-flash")

    def test_a_roles_worker_model_is_accepted(self):
        from agent_harness.config import effective_roles
        cfg = self.load(roles={"worker": {"model": "glm-4.7"}}, wake_probe_model="glm-4.7")
        self.assertEqual(effective_roles(cfg)["worker"]["model"], "glm-4.7")

    def test_unknown_runtimes_are_refused_with_the_key_named(self):
        for roles in ({"worker": {"runtime": "gemini"}},
                      {"worker": {"runtime": "zai"}},
                      {"manager": {"runtime": "zai"}},
                      {"reviewer": {"runtime": "zai"}}):
            with self.subTest(roles=roles):
                with self.assertRaises(ValueError) as refused:
                    self.load(roles=roles)
                name = next(iter(roles))
                self.assertIn(f"roles.{name}.runtime", str(refused.exception))

    def test_bad_values_are_refused_with_the_key_named(self):
        for roles in ({"worker": {"effort": "extreme"}},
                      {"worker": {"model": "two words"}},
                      {"worker": {"model": ""}},
                      {"worker": {"provider": "openai"}},
                      {"manager": {"effort": 7}},
                      {"reviewer": {"model": ""}}):
            with self.subTest(roles=roles):
                with self.assertRaises(ValueError) as refused:
                    self.load(roles=roles)
                role = next(iter(roles))
                key = next(iter(roles[role]))
                self.assertIn(f"roles.{role}.{key}", str(refused.exception))

    def test_unknown_roles_and_keys_are_refused(self):
        for roles in ({"intern": {}}, {"worker": {"turbo": True}}, {"manager": 4}):
            with self.subTest(roles=roles):
                with self.assertRaises(ValueError) as refused:
                    self.load(roles=roles)
                text = str(refused.exception)
                self.assertTrue("roles" in text and ("intern" in text or "turbo" in text
                                                     or "manager" in text), text)

    def test_a_fallback_on_the_same_account_is_refused(self):
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"manager": {"runtime": "claude", "model": "claude-opus-5-5",
                                         "effort": "xhigh",
                                         "fallback": {"runtime": "claude", "model": "x", "effort": "low"}}})
        self.assertIn("roles.manager.fallback", str(refused.exception))
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"worker": {"fallback": {"runtime": "pi", "provider": "zai",
                                                     "model": "glm-4.7", "effort": "low"}}})
        self.assertIn("roles.worker.fallback", str(refused.exception))

    def test_a_fallback_on_another_account_is_stored(self):
        from agent_harness.config import effective_roles
        fallback = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}
        roles = effective_roles(self.load(roles={"worker": {"fallback": fallback}}))
        self.assertEqual(roles["worker"]["fallback"], fallback)  # stored, not used yet

    def test_an_ocr_reviewer_effort_must_be_an_ocr_preset(self):
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"reviewer": {"runtime": "ocr", "model": "glm-5.3", "effort": "max"}})
        self.assertIn("roles.reviewer.effort", str(refused.exception))
        self.load(roles={"reviewer": {"runtime": "ocr", "model": "glm-5.3", "effort": "high"}})

    def test_the_wake_greeting_must_target_the_effective_worker(self):
        with self.assertRaises(ValueError) as refused:
            self.load(worker_model="glm-4.7")
        self.assertIn("wake_probe", str(refused.exception))
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"worker": {"model": "glm-4.7"}})
        self.assertIn("wake_probe", str(refused.exception))
        # In sync, both load.
        self.load(worker_model="glm-4.7", wake_probe_model="glm-4.7",
                  roles={"worker": {"model": "glm-4.7", "provider": "zai"}})

    def test_an_old_key_effort_must_still_be_a_real_effort(self):
        with self.assertRaises(ValueError) as refused:
            self.load(worker_effort="extreme")
        self.assertIn("worker", str(refused.exception))


class ProjectConfigTests(FolderTestCase):
    """The project file: only `roles`, merged per key, below a flag."""

    def path(self):
        return self.repo / ".trypulacion" / "config.json"

    def write_project(self, document):
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_text(json.dumps(document))
        return self.path()

    def test_a_missing_project_file_is_fine(self):
        from agent_harness.config import load_project_roles
        self.assertEqual(load_project_roles(self.path()), {})

    def test_only_roles_is_accepted(self):
        from agent_harness.config import load_project_roles
        self.assertEqual(load_project_roles(self.write_project(
            {"roles": {"worker": {"model": "glm-4.7"}}})), {"worker": {"model": "glm-4.7"}})
        self.assertEqual(load_project_roles(self.write_project({"roles": {}})), {})
        self.assertEqual(load_project_roles(self.write_project({})), {})

    def test_any_other_key_is_refused_with_the_key_and_file_named(self):
        from agent_harness.config import load_project_roles
        for document in ({"worker_model": "glm-4.7"}, {"memory_dir": "/tmp/x"},
                         {"roles": {}, "notify_command": ["say"]}, {"pi_bin": "/bin/pi"}):
            with self.subTest(document=document):
                self.write_project(document)
                with self.assertRaises(ValueError) as refused:
                    load_project_roles(self.path())
                text = str(refused.exception)
                self.assertIn(next(k for k in document if k != "roles"), text)
                self.assertIn(str(self.path()), text)

    def test_a_malformed_project_file_is_refused_with_its_path(self):
        from agent_harness.config import load_project_roles
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_text("{not json")
        with self.assertRaises(ValueError) as refused:
            load_project_roles(self.path())
        self.assertIn(str(self.path()), str(refused.exception))
        self.path().write_text(json.dumps(["roles"]))
        with self.assertRaises(ValueError) as refused:
            load_project_roles(self.path())
        self.assertIn(str(self.path()), str(refused.exception))

    def test_a_project_fragment_is_validated_with_its_file_named(self):
        from agent_harness.config import load_project_roles
        self.write_project({"roles": {"worker": {"runtime": "gemini"}}})
        with self.assertRaises(ValueError) as refused:
            load_project_roles(self.path())
        text = str(refused.exception)
        self.assertIn("worker.runtime", text)
        self.assertIn(str(self.path()), text)

    def test_the_project_file_merges_per_key(self):
        from agent_harness.config import effective_roles
        with tempfile.TemporaryDirectory() as home:
            cfg = Config.load(write_config(home, worker_model="glm-5.3"))
            self.write_project({"roles": {"worker": {"fallback": {"runtime": "codex",
                                                                  "model": "gpt-terra-6.1",
                                                                  "effort": "high"}}}})
            roles = effective_roles(cfg, project_root=self.repo)
            # Only the fallback changed; every other key keeps the global value.
            self.assertEqual(roles["worker"]["model"], "glm-5.3")
            self.assertEqual(roles["worker"]["runtime"], "pi")
            self.assertEqual(roles["worker"]["fallback"],
                             {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"})
            self.assertEqual(roles["manager"], GOLDEN_DEFAULT_ROLES["manager"])
            self.assertEqual(roles["reviewer"], GOLDEN_DEFAULT_ROLES["reviewer"])

    def test_a_flag_beats_the_project_file_which_beats_the_global_file(self):
        from agent_harness.config import effective_roles
        with tempfile.TemporaryDirectory() as home:
            cfg = Config.load(write_config(home, worker_model="glm-5.3"))
            self.write_project({"roles": {"worker": {"model": "glm-4.7"}}})
            roles = effective_roles(cfg, project_root=self.repo)
            self.assertEqual(roles["worker"]["model"], "glm-4.7")  # project beats global
            flagged = effective_roles(cfg, project_root=self.repo,
                                      overrides={"worker": {"runtime": "jcode"}})
            self.assertEqual(flagged["worker"]["runtime"], "jcode")  # flag beats project
            self.assertEqual(flagged["worker"]["model"], "glm-5.3-flash")  # jcode pins
            self.assertEqual(flagged["worker"]["effort"], "max")

    def test_sources_name_default_global_project_and_flag(self):
        from agent_harness.config import resolve_roles
        with tempfile.TemporaryDirectory() as home:
            # A hand-written minimal file: only the keys it sets count as the
            # global source; everything else stays the built-in default.
            global_path = Path(home) / "config.json"
            global_path.write_text(json.dumps(
                {"profile": "manager", "worker_model": "glm-5.3",
                 "supervisor": {"provider": "claude", "model": "claude-opus-4", "effort": "high"}}))
            cfg = Config.load(global_path)
            roles, sources = resolve_roles(cfg, project_root=self.repo)
            self.assertEqual(sources["manager"]["model"], str(global_path))
            self.assertEqual(sources["manager"]["runtime"], str(global_path))
            self.assertEqual(sources["worker"]["model"], str(global_path))
            self.assertEqual(sources["worker"]["runtime"], "default")
            self.assertEqual(sources["worker"]["provider"], "default")
            # The reviewer's default derives from the worker, so it carries the
            # same source as the value it follows.
            self.assertEqual(sources["reviewer"]["model"], str(global_path))
            self.write_project({"roles": {"worker": {"model": "glm-4.7"}}})
            roles, sources = resolve_roles(cfg, project_root=self.repo)
            self.assertEqual(sources["worker"]["model"], str(self.path()))
            self.assertEqual(sources["worker"]["runtime"], "default")
            flagged, sources = resolve_roles(cfg, project_root=self.repo,
                                             overrides={"worker": {"runtime": "jcode"}})
            self.assertEqual(sources["worker"]["runtime"], "flag")
            # The flag switched the runtime, so jcode's pinned identity
            # replaces the project's model.
            self.assertEqual(flagged["worker"]["model"], "glm-5.3-flash")
            self.assertEqual(sources["worker"]["model"], "default")


class ConfigShowTests(FolderTestCase):
    """`config show` prints each effective role value and where it came from."""

    def show(self, *argv):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["--home", str(home), "config", "show", *argv])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_show_resolves_reviewer_fallback_from_project(self):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        (home / "config.json").write_text(json.dumps(explicit_profile()))
        project = self.repo / ".trypulacion" / "config.json"
        project.parent.mkdir(parents=True)
        fallback = {"runtime": "codex", "model": "gpt-test", "effort": "high"}
        project.write_text(json.dumps({"roles": {"reviewer": {"fallback": fallback}}}))
        code, out, err = self.show("--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["roles"]["reviewer"]["fallback"],
                         {"value": fallback, "source": str(project)})

    def test_a_default_profile_shows_every_value_as_default(self):
        # A minimal global file sets nothing: every source is "default".
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        (home / "config.json").write_text("{}")
        import os
        binary = self.root / "claude"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}):
            code, out, err = self.show("--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["roles"]["worker"]["model"],
                         {"value": None, "source": "default", "label": "CLI default"})
        self.assertEqual(report["roles"]["manager"]["runtime"],
                         {"value": "claude", "source": "default"})
        self.assertEqual(report["roles"]["worker"]["fallback"],
                         {"value": None, "source": "default"})
        self.assertEqual(report["roles"]["reviewer"]["fallback"],
                         {"value": None, "source": "default"})

    def test_show_omits_pi_provider_for_non_pi_worker(self):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        (home / "config.json").write_text(json.dumps(explicit_profile(roles={"worker": {
            "runtime": "codex", "model": "gpt-6.1-terra", "effort": "high",
            "fallback": {"runtime": "pi", "model": "glm-5.3", "effort": "max"}}},
            wake_probe_provider="codex", wake_probe_model="gpt-6.1-terra")))
        code, out, err = self.show("--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("provider", json.loads(out)["roles"]["worker"])

    def test_show_names_the_global_and_project_files(self):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        global_path = home / "config.json"
        global_path.write_text(json.dumps(explicit_profile(worker_model="glm-4.7",
                                                            wake_probe_model="glm-4.7")))
        project = self.repo / ".trypulacion" / "config.json"
        project.parent.mkdir(parents=True)
        project.write_text(json.dumps({"roles": {"worker": {"fallback": None}}}))
        code, out, err = self.show("--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["global_config"], str(global_path))
        self.assertEqual(report["project_config"], str(project))
        self.assertEqual(report["roles"]["worker"]["model"],
                         {"value": "glm-4.7", "source": str(global_path)})
        self.assertEqual(report["roles"]["worker"]["fallback"],
                         {"value": None, "source": str(project)})
        self.assertEqual(report["roles"]["worker"]["runtime"],
                         {"value": "pi", "source": str(global_path)})

    def test_a_refused_project_file_fails_show_with_its_path(self):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        (home / "config.json").write_text("{}")
        project = self.repo / ".trypulacion" / "config.json"
        project.parent.mkdir(parents=True)
        project.write_text(json.dumps({"memory_dir": "/tmp/x"}))
        code, out, err = self.show("--folder", str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("memory_dir", err)
        self.assertIn(str(project), err)


class CallRolesTests(RepairTestCase):
    """Each call records the roles it resolved; a resume keeps them."""

    def scripted_model_runs(self, *runs):
        """ScriptedPi answering with whichever model the launch requested."""
        class ModelScriptedPi(ScriptedPi):
            def __call__(self, cmd, **kwargs):
                requested = None
                if self.scripted_launch(cmd) and cmd[0] != sys.executable and "--model" in cmd:
                    requested = cmd[cmd.index("--model") + 1]
                proc = super().__call__(cmd, **kwargs)
                if isinstance(proc, AnswerProcess) and requested:
                    text = proc.stdout.getvalue().replace('"model": "glm-5.3"',
                                                          f'"model": "{requested}"')
                    proc.stdout = io.StringIO(text)
                return proc
        scripted = ModelScriptedPi(runs)
        patcher = mock.patch.object(worker_module.subprocess, "Popen", side_effect=scripted)
        patcher.start()
        self.addCleanup(patcher.stop)
        return scripted

    def test_call_json_records_the_resolved_roles(self):
        self.scripted({"text": report_text()})
        call_id = self.start_call()
        _, spec, _ = self.workers.read(call_id)
        self.assertEqual(spec["roles"], GOLDEN_DEFAULT_ROLES)
        self.assertEqual(spec["model"], "glm-5.3")

    def test_a_project_file_overrides_the_worker_model(self):
        project = self.repo / ".trypulacion" / "config.json"
        project.parent.mkdir(parents=True)
        project.write_text(json.dumps({"roles": {"worker": {"model": "glm-4.7"}}}))
        scripted = self.scripted_model_runs({"text": report_text()})
        call_id = self.start_call()
        _, spec, _ = self.workers.read(call_id)
        self.assertEqual(spec["model"], "glm-4.7")
        self.assertEqual(spec["roles"]["worker"]["model"], "glm-4.7")
        self.assertEqual(spec["roles"]["manager"], GOLDEN_DEFAULT_ROLES["manager"])
        status = self.run_call(call_id)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertEqual(scripted.launches[0][scripted.launches[0].index("--model") + 1],
                         "glm-4.7")

    def test_a_malformed_project_file_refuses_the_call(self):
        project = self.repo / ".trypulacion" / "config.json"
        project.parent.mkdir(parents=True)
        project.write_text("{not json")
        with self.assertRaises(ValueError) as refused:
            self.workers.start(self.repo, self.stage, ["read"], grants=[self.memory])
        self.assertIn(str(project), str(refused.exception))

    def test_a_resumed_call_keeps_its_recorded_worker(self):
        self.scripted({"text": report_text()}, {"text": report_text()})
        first = self.start_call()
        self.assertEqual(self.run_call(first)["state"], "finished")
        # The profile changes between the two calls.
        self.cfg.worker_model = "glm-4.7"
        self.cfg.wake_probe_model = "glm-4.7"
        resumed = self.workers.resume(first, "please finish it")
        self.assertEqual(resumed["status"], "started", resumed)
        second = resumed["call_id"]
        _, spec, _ = self.workers.read(second)
        self.assertEqual(spec["model"], "glm-5.3")  # the recorded model
        self.assertEqual(spec["roles"], GOLDEN_DEFAULT_ROLES)
        status = self.run_call(second)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertIn("--model", status["command"])
        self.assertEqual(status["command"][status["command"].index("--model") + 1], "glm-5.3")


class FolderProtectionTests(FolderTestCase):
    """The worker sandbox denies writing the project configuration."""

    def test_the_project_config_is_protected_like_the_checks_file(self):
        _, files = Folder(self.repo).protected()
        self.assertIn(self.repo / ".trypulacion" / "config.json", files)
        # And the denial holds before the file exists, exactly like checks.json.
        self.assertFalse((self.repo / ".trypulacion" / "config.json").exists())
        profile = seatbelt_profile([self.repo], *Folder(self.repo).protected())
        self.assertIn(f'(literal "{self.repo / ".trypulacion" / "config.json"}")', profile)


class ManagerIdentityTests(unittest.TestCase):
    """The manager prompt's worker identity follows the effective worker."""

    def test_the_default_identity_is_today_exact_text(self):
        from agent_harness.contract import manager_worker_identity
        self.assertEqual(manager_worker_identity(GOLDEN_DEFAULT_ROLES["worker"]),
                         GOLDEN_DEFAULT_WORKER_IDENTITY)

    def test_a_configured_worker_gets_its_own_identity(self):
        from agent_harness.contract import manager_worker_identity
        identity = manager_worker_identity({"runtime": "pi", "provider": "zai",
                                            "model": "glm-4.7", "effort": "high",
                                            "fallback": None})
        self.assertIn("glm-4.7", identity)
        self.assertIn("pi", identity)
        self.assertNotIn("with no fallback", identity)
        self.assertNotIn("fallback", identity)
        jcode = manager_worker_identity({"runtime": "jcode", "provider": "zai",
                                         "model": "glm-5.3-flash", "effort": "max",
                                         "fallback": None})
        self.assertIn("jcode", jcode)
        self.assertIn("glm-5.3-flash", jcode)

    def test_a_configured_fallback_is_part_of_the_worker_identity(self):
        # Item 4b-7: the identity names the configured fallback and what it
        # does (new calls while the account is drained; resumes keep the
        # recorded runtime).
        from agent_harness.contract import manager_worker_identity
        identity = manager_worker_identity(
            {"runtime": "pi", "provider": "zai", "model": "glm-5.3", "effort": "max",
             "fallback": {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}})
        self.assertIn("configured fallback", identity)
        self.assertIn("gpt-terra-6.1", identity)
        self.assertIn("drained", identity)
        self.assertIn("resume keeps the runtime", identity)

    def test_the_manager_prompt_carries_the_identity(self):
        from agent_harness.contract import manager_worker_identity
        self.assertIn("{worker_identity}", MANAGER)
        prompt = MANAGER.format(worker_identity=manager_worker_identity(GOLDEN_DEFAULT_ROLES["worker"]))
        self.assertIn(GOLDEN_DEFAULT_WORKER_IDENTITY, prompt)
        self.assertIn(".docs/<type>/", prompt)


class RuntimeRoleListTests(unittest.TestCase):
    """Adapters gain a role list: manager = claude, codex; worker = pi, jcode,
    codex and (item 8c-1) claude; reviewer = ocr, pi, jcode, claude (OCR is a
    reviewer backend, not an adapter)."""

    def load(self, **fields):
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            return Config.load(write_config(home, **fields))

    def test_codex_reviewer_is_accepted_in_global_and_project_config(self):
        from agent_harness.config import effective_roles
        role = {"runtime": "codex", "model": "gpt-6", "effort": "high"}
        cfg = self.load(roles={"reviewer": role})
        self.assertEqual(effective_roles(cfg)["reviewer"], role)
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / ".trypulacion").mkdir()
            (project / ".trypulacion" / "config.json").write_text(
                json.dumps({"roles": {"reviewer": role}}))
            self.assertEqual(effective_roles(Config(), project_root=project)["reviewer"], role)

    def test_every_adapter_names_its_roles(self):
        from agent_harness import runtimes
        expected = {"pi": ("worker", "reviewer", "manager"), "jcode": ("worker", "reviewer", "manager"),
                    "claude": ("manager", "worker", "reviewer"),
                    "codex": ("manager", "worker", "reviewer")}
        for name, roles in expected.items():
            self.assertEqual(runtimes.get(name).roles, roles, name)
        self.assertEqual(runtimes.worker_names(), ("pi", "jcode", "claude", "codex"))

    def test_an_unconfigured_reviewer_inherits_the_codex_worker(self):
        # A reviewer with no identity follows the resolved worker.
        from agent_harness.config import effective_roles
        cfg = Config(review_backend=None, ocr_model=None, roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                       "effort": "high"}})
        self.assertEqual(effective_roles(cfg)["reviewer"],
                         {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"})
        # Legacy Pi keys do not override the Codex worker identity.
        cfg = Config(worker_model="glm-4.7", worker_effort="high", review_backend=None, ocr_model=None,
                     roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                       "effort": "high"}})
        self.assertEqual(effective_roles(cfg)["reviewer"],
                         {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"})
        # A reviewer layer still wins over every fallback.
        cfg = Config(roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                       "effort": "high"},
                            "reviewer": {"model": "glm-4.7"}})
        self.assertEqual(effective_roles(cfg)["reviewer"]["model"], "glm-4.7")

    def test_the_wake_greeting_follows_the_worker_runtime_account(self):
        # Review f6257f67cae6: the greeting's account and model derive from
        # the effective worker RUNTIME, never roles.worker.provider (which
        # validation pins to "zai") — the codex worker greets through the
        # Codex CLI on the codex account with the codex worker's model, so
        # the greeting writes the cooldown under the same key the readers
        # use; pi and jcode keep today's Pi hello on the one Z.ai account.
        from agent_harness.config import wake_greeting
        codex = Config(roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                         "effort": "high"}})
        self.assertEqual(wake_greeting(codex), {"provider": "codex",
                                                "model": "gpt-terra-6.1",
                                                "effort": codex.wake_probe_effort})
        pi = Config()
        self.assertEqual(wake_greeting(pi), {"provider": "zai", "model": "glm-5.3",
                                             "effort": pi.wake_probe_effort})
        jcode = Config(worker_runtime="jcode")
        self.assertEqual(wake_greeting(jcode)["provider"], "zai")
        self.assertEqual(wake_greeting(jcode)["model"], "glm-5.3")  # the Pi identity, not the pin

    def test_a_codex_worker_profile_loads_with_the_wake_keys_on_its_account(self):
        # The Config.load cross-check now points a codex worker profile at
        # the codex account: the wake keys must match it, and do when set.
        cfg = self.load(roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                         "effort": "high"}},
                        wake_probe_provider="codex", wake_probe_model="gpt-terra-6.1")
        self.assertEqual(cfg.wake_probe_provider, "codex")
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                         "effort": "high"}})
        self.assertIn("codex/gpt-terra-6.1", str(refused.exception))

    def test_config_accepts_claude_for_the_worker_and_reviewer_roles(self):
        # Item 8c-1: the Claude adapter carries the worker and reviewer roles,
        # so a fragment, the merged whole and the account rules accept it. A
        # claude worker sits on the claude account (never zai), so it is a
        # valid fallback under a drained pi primary and vice versa, and the
        # claude manager remains the only runtime with no worker role beside
        # it being a manager too.
        from agent_harness.config import effective_roles, check_role_fragment
        check_role_fragment("worker", {"runtime": "claude"})
        check_role_fragment("reviewer", {"runtime": "claude"})
        cfg = self.load(roles={"worker": {"runtime": "claude",
                                          "model": "claude-sonnet-5", "effort": "high"}},
                        wake_probe_provider="claude", wake_probe_model="claude-sonnet-5")
        self.assertEqual(effective_roles(cfg)["worker"]["runtime"], "claude")
        # The claude worker greets on its own account with its own model.
        from agent_harness.config import wake_greeting
        self.assertEqual(wake_greeting(cfg), {"provider": "claude",
                                              "model": "claude-sonnet-5",
                                              "effort": cfg.wake_probe_effort})
        # A claude fallback under a pi primary is a different account, and a
        # claude primary may fall back to pi.
        both = self.load(roles={"worker": {"runtime": "pi", "model": "glm-4.7",
                                           "effort": "max",
                                           "fallback": {"runtime": "claude",
                                                        "model": "claude-sonnet-5",
                                                        "effort": "high"}}},
                        wake_probe_model="glm-4.7")
        self.assertEqual(effective_roles(both)["worker"]["fallback"]["runtime"], "claude")

    def test_the_reviewer_follows_a_claude_worker_and_needs_its_own_identity(self):
        # With the worker on claude the default reviewer is claude too,
        # following the worker's identity; an explicit claude reviewer layer
        # must name the model and effort itself — the Pi defaults never apply
        # to a runtime Pi cannot run.
        from agent_harness.config import effective_roles
        cfg = Config(review_backend=None, ocr_model=None, roles={"worker": {"runtime": "claude", "model": "claude-sonnet-5",
                                       "effort": "high"}})
        self.assertEqual(effective_roles(cfg)["reviewer"],
                         {"runtime": "claude", "model": "claude-sonnet-5",
                          "effort": "high"})
        explicit = Config(roles={"reviewer": {"runtime": "claude",
                                              "model": "claude-haiku-4-5-20251001",
                                              "effort": "high"}})
        self.assertEqual(effective_roles(explicit)["reviewer"]["model"],
                         "claude-haiku-4-5-20251001")
        for partial in ({"reviewer": {"runtime": "claude"}},
                        {"reviewer": {"runtime": "claude",
                                      "model": "claude-haiku-4-5-20251001"}}):
            with self.subTest(partial=partial):
                with self.assertRaises(ValueError) as refused:
                    effective_roles(Config(roles=partial))
                self.assertIn("roles.reviewer.", str(refused.exception))
                self.assertIn("claude", str(refused.exception))


class ReviewFixValidationTests(unittest.TestCase):
    """The item 8b review's validation fixes (C1-C6)."""

    def load(self, **fields):
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            return Config.load(write_config(home, **fields))

    def test_a_worker_fallback_on_the_shared_zai_account_is_refused(self):
        # C1: pi and jcode are two runtimes on the ONE Z.ai account, so a
        # worker fallback on either under the other is same-account.
        for primary, fallback in (("pi", "jcode"), ("jcode", "pi")):
            with self.subTest(primary=primary):
                with self.assertRaises(ValueError) as refused:
                    self.load(worker_runtime=primary,
                              roles={"worker": {"fallback": {"runtime": fallback,
                                                             "model": "glm-5.3", "effort": "max"}}})
                self.assertIn("roles.worker.fallback", str(refused.exception))
                self.assertIn("different account", str(refused.exception))

    def test_a_worker_fallback_must_name_a_worker_capable_runtime(self):
        # Review 2d263844b623 finding 6: a worker fallback is launched by the
        # drained-account switch, so it must name a runtime that can run
        # worker calls on another account. Since item 8c-1 every registered
        # runtime except none carries the worker role (pi, jcode, codex and
        # claude), so the guard now refuses the unregistered names.
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"worker": {"fallback": {"runtime": "zai",
                                                       "model": "glm-3", "effort": "high"}}})
        self.assertIn("roles.worker.fallback", str(refused.exception))
        self.assertIn(".runtime must be one of", str(refused.exception))
        self.assertIn("codex", str(refused.exception))
        self.assertIn("jcode", str(refused.exception))
        self.assertIn("pi", str(refused.exception))
        self.assertIn("claude", str(refused.exception))

    def test_a_codex_primary_and_a_zai_fallback_are_different_accounts(self):
        # Item 4b: the account is the runtime's own (item 4a's cooldown key —
        # the one Z.ai account pi and jcode share, the runtime itself for any
        # other), never the pinned `provider` label: a codex primary may name
        # a pi/jcode fallback (the Z.ai account) and vice versa, exactly the
        # two directions the fallback switch needs.
        for roles, wake in (({"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                       "effort": "high",
                                       "fallback": {"runtime": "pi", "model": "glm-5.3",
                                                    "effort": "max"}}},
                             {"wake_probe_provider": "codex", "wake_probe_model": "gpt-terra-6.1"}),
                            ({"worker": {"fallback": {"runtime": "codex",
                                                       "model": "gpt-terra-6.1",
                                                       "effort": "high"}}}, {})):
            with self.subTest(roles=roles):
                resolved = effective_roles(self.load(roles=roles, **wake))
                self.assertIsInstance(resolved["worker"]["fallback"], dict)

    def test_a_manager_fallback_must_name_a_manager_runtime(self):
        # C2: the manager fallback IS the headless failover, so it may only
        # name a manager-capable runtime.
        for runtime in ("ocr",):
            with self.subTest(runtime=runtime):
                with self.assertRaises(ValueError) as refused:
                    self.load(roles={"manager": {"fallback": {"runtime": runtime, "model": "m",
                                                              "effort": "low"}}})
                self.assertIn("roles.manager.fallback", str(refused.exception))

    def test_fallback_unknown_keys_are_named_before_the_shape_check(self):
        # C3: a fallback with unknown keys reports the keys, whichever else is
        # wrong with it.
        with self.assertRaises(ValueError) as refused:
            self.load(roles={"worker": {"fallback": {"runtime": "codex", "model": "m",
                                                     "effort": "high", "turbo": True}}})
        self.assertIn("roles.worker.fallback has unknown keys: turbo", str(refused.exception))

    def test_ocr_reviewer_identity_merges_per_key(self):
        # C4: a higher layer's model without a runtime still applies.
        from agent_harness.config import ocr_reviewer_identity
        cfg = Config(roles={"reviewer": {"runtime": "ocr", "model": "glm-5.3", "effort": "medium"}})
        with tempfile.TemporaryDirectory() as project:
            root = Path(project)
            (root / ".git").mkdir()  # not a repository: project_root_of falls back to the folder
            self.assertEqual(ocr_reviewer_identity(cfg, root)["model"], "glm-5.3")
            (root / ".trypulacion").mkdir()
            (root / ".trypulacion" / "config.json").write_text(
                json.dumps({"roles": {"reviewer": {"model": "glm-4.7"}}}))
            identity = ocr_reviewer_identity(cfg, root)
            self.assertEqual((identity["model"], identity["effort"]), ("glm-4.7", "medium"))

    def test_the_runtimes_table_uses_the_resolved_worker_values(self):
        # C5: with the effective worker on jcode, the pi entry is the
        # configured (layered) worker identity, not the raw old keys.
        from agent_harness.config import worker_runtime_identities
        cfg = Config(worker_runtime="jcode", worker_model="glm-5.3")
        with tempfile.TemporaryDirectory() as project:
            root = Path(project)
            (root / ".trypulacion").mkdir()
            (root / ".trypulacion" / "config.json").write_text(
                json.dumps({"roles": {"worker": {"model": "glm-4.7", "effort": "high"}}}))
            identities = worker_runtime_identities(cfg, project_root=root)
            self.assertEqual(identities["pi"], {"model": "glm-4.7", "effort": "high"})
            self.assertEqual(identities["jcode"], {"model": "glm-5.3-flash", "effort": "max"})

    def test_a_review_call_whose_reviewer_runtime_is_ocr_is_refused_cleanly(self):
        # C6: an OCR review never starts a worker call; a review-role stage
        # resolving to the ocr runtime is refused with the worker gate's
        # error, never an UnknownRuntime traceback.
        cfg = Config(roles={"reviewer": {"runtime": "ocr"}})
        with tempfile.TemporaryDirectory() as project:
            root = Path(project)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.name", "T")
            git(repo, "config", "user.email", "t@t")
            (repo / "a").write_text("x")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "i")
            home = root / "home"
            home.mkdir()
            cfg.pi_bin, cfg.scratch_dir = str(home / "pi"), str(root / "scratch")
            (home / "pi").write_text("#!/bin/sh\n")
            (home / "pi").chmod(0o700)
            workers = WorkerCalls(cfg, Store(home / ".runtime"), home)
            try:
                with self.assertRaisesRegex(
                        ValueError, 'worker runtime must be "pi", "jcode", "codex" or "claude"'):
                    workers.start(repo, {"title": "review", "task": "read the package",
                                         "acceptance": "verdicts", "role": "task_review",
                                         "skills": []},
                                  ["read"], mode="superpowers")
            finally:
                workers.store.db.close()


class FollowUpReviewTests(unittest.TestCase):
    """The item 8b follow-up review's fixes."""

    def load(self, **fields):
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            return Config.load(write_config(home, **fields))

    def project_path(self, document):
        """A project config.json written under a fresh temporary root."""
        import tempfile
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name) / ".trypulacion" / "config.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(document))
        return path

    def test_a_fallback_nested_inside_a_fallback_is_refused(self):
        # One level only: a fallback entry's own `fallback` key — even a null
        # one — is refused, in the global roles and in a project file alike.
        entries = {
            "manager": {"runtime": "claude", "model": "claude-opus-5-5", "effort": "xhigh",
                        "fallback": {"runtime": "codex", "model": "gpt-6-sol", "effort": "high",
                                     "fallback": {"runtime": "claude", "model": "m", "effort": "low"}}},
            "worker": {"fallback": {"runtime": "codex", "model": "gpt-terra-6.1",
                                     "effort": "high", "fallback": None}},
        }
        from agent_harness.config import load_project_roles
        for role, entry in entries.items():
            with self.subTest(role=role):
                with self.assertRaises(ValueError) as refused:
                    self.load(roles={role: entry})
                self.assertIn(f"roles.{role}.fallback", str(refused.exception))
                path = self.project_path({"roles": {role: entry}})
                with self.assertRaises(ValueError) as refused:
                    load_project_roles(path)
                self.assertIn(f"{path}.{role}.fallback", str(refused.exception))

    def test_an_ocr_reviewer_effort_is_refused_in_the_merged_light_identity(self):
        # low/medium/high whichever way the OCR identity is built: a layer's
        # xhigh/max effort is refused over an OCR reviewer runtime and over
        # the old review_backend=ocr key alike (the light readers bypass the
        # merged check in check_effective_roles).
        from agent_harness.config import ocr_reviewer_identity
        for fields in ({"roles": {"reviewer": {"runtime": "ocr", "model": "glm-5.3",
                                                "effort": "max"}}},
                       {"review_backend": "ocr", "roles": {"reviewer": {"effort": "xhigh"}}}):
            with self.subTest(fields=fields):
                with self.assertRaises(ValueError) as refused:
                    ocr_reviewer_identity(Config(**fields))
                self.assertIn("roles.reviewer.effort", str(refused.exception))
                self.assertIn("low, medium, high", str(refused.exception))

    def test_the_plain_ocr_effort_key_is_named_where_it_was_read(self):
        # Item 4b chore: the refusal names the key the effort actually came
        # from — the plain `ocr_effort` on the direct path (a constructed
        # Config or recorded profile; a loaded profile has already refused
        # the value), `roles.reviewer.effort` on the merged path above.
        from agent_harness.config import ocr_reviewer_identity
        with self.assertRaises(ValueError) as refused:
            ocr_reviewer_identity(Config(ocr_effort="xhigh"))
        self.assertIn("ocr_effort must be one of", str(refused.exception))
        self.assertIn("low, medium, high", str(refused.exception))
        self.assertNotIn("roles.reviewer.effort", str(refused.exception))

    def test_a_project_ocr_reviewer_effort_is_refused_with_the_file_named(self):
        from agent_harness.config import load_project_roles
        path = self.project_path({"roles": {"reviewer": {"runtime": "ocr",
                                                          "model": "glm-5.3",
                                                          "effort": "xhigh"}}})
        with self.assertRaises(ValueError) as refused:
            load_project_roles(path)
        text = str(refused.exception)
        self.assertIn(f"{path}.reviewer.effort", text)
        self.assertIn("low, medium, high", text)

    def test_a_pinned_pi_or_jcode_reviewer_wins_over_an_old_ocr_backend(self):
        # A roles layer pinning reviewer.runtime to pi/jcode makes the reviewer
        # that runtime even when the old review_backend says ocr, and an OCR
        # run asked for directly keeps today's ocr_* identity — a Pi
        # reviewer's model and effort are never pinned as the OCR identity.
        from agent_harness.config import ocr_reviewer_identity, review_backend_of
        for runtime in ("pi", "jcode"):
            with self.subTest(runtime=runtime):
                cfg = Config(review_backend="ocr",
                             roles={"reviewer": {"runtime": runtime, "model": "glm-4.7",
                                                 "effort": "high"}})
                self.assertEqual(review_backend_of(cfg), "pi")
                self.assertEqual(ocr_reviewer_identity(cfg),
                                 {"runtime": "ocr", "model": "glm-5.3", "effort": "high"})


class ProjectLayerTests(HarnessTestCase):
    """The project file applies everywhere a folder is known (review B): the
    headless engine's own fake-provider harness, with a project config."""

    def setUp(self):
        super().setUp()
        (self.repo / ".trypulacion").mkdir()
        (self.repo / ".trypulacion" / "config.json").write_text(json.dumps(
            {"roles": {"worker": {"model": "glm-4.7"}, "manager": {"model": "claude-opus-4"}}}))

    def test_the_project_roles_reach_add_the_wake_greeting_and_the_consult(self):
        # engine.add: the default supervisor pair follows the project's
        # manager model, and the wake greeting it arms greets the project's
        # worker at its model.
        job = self.engine.add("Create greeting", self.repo)
        self.assertEqual(job["supervisor"],
                         {"provider": "claude", "model": "claude-opus-4", "effort": "xhigh"})
        self.assertIn(("zai", "glm-4.7", "low"), self.providers.greetings)
        # consult: the payload's worker block, the runtimes table and the
        # prompt's worker identity all follow the project's worker.
        self.providers.greetings.clear()
        self.engine.wake()
        manager = self.providers.managers()[0]
        payload = json.loads(manager["prompt"].split("INPUT DATA:\n", 1)[1])
        self.assertEqual(payload["worker"]["model"], "glm-4.7")
        self.assertEqual(payload["worker"]["runtimes"]["pi"],
                         {"model": "glm-4.7", "effort": "max"})
        self.assertIn("The worker is the configured worker", manager["prompt"])

    def test_chosen_supervisor_completes_from_the_project_manager(self):
        from agent_harness.headless import chosen_supervisor
        self.assertIsNone(chosen_supervisor(self.cfg, None, None, None))
        self.assertEqual(chosen_supervisor(self.cfg, None, None, None,
                                           project_root=self.repo),
                         None)  # no flag at all: still no explicit supervisor
        self.assertEqual(chosen_supervisor(self.cfg, "claude", None, None,
                                           project_root=self.repo),
                         {"provider": "claude", "model": "claude-opus-4", "effort": "xhigh"})
        self.assertEqual(chosen_supervisor(self.cfg, "claude", None, None),
                         {"provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh"})


class Sha256CreateOnlySnapshotTests(FolderTestCase):
    """The item 3 review chore: the create-only ref update must not hardcode a
    40-zero old OID (SHA-256 repositories use 64-digit object names)."""

    def test_a_create_only_snapshot_works_in_a_sha256_repository(self):
        from agent_harness.folder import REF_PREFIX
        repo = self.root / "sha256"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main", "--object-format=sha256")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "user.email", "test@example.invalid")
        (repo / "a.txt").write_text("base\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "initial")
        folder = Folder(repo)
        scratch = self.root / "scratch"
        ref = f"{REF_PREFIX}/abcdefabcdef/base"
        commit = folder.snapshot(ref, "create-only snapshot", scratch, create_only=True)
        self.assertEqual(git(repo, "rev-parse", ref), commit)
        with self.assertRaises(RuntimeError):
            folder.snapshot(ref, "second writer", scratch / "second", create_only=True)
        self.assertEqual(git(repo, "rev-parse", ref), commit)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
