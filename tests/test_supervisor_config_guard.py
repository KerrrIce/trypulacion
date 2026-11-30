"""A8: supervisor config directories that the sandbox cannot read.

Orca can run Codex with a CODEX_HOME inside its private data folder and keeps
Claude profiles under it as well; after A1 that folder is unreadable inside
every sandbox. These tests pin the one shared path check
(`sandbox.config_dir_conflict`), the pre-Popen refusal of a chosen supervisor
whose CODEX_HOME/CLAUDE_CONFIG_DIR resolves there (fake providers, so nothing
real is launched), the doctor report for both variables, and the skill-text
regression: `skills/trypulacion/SKILL.md` must not regain Paseo
permission-mode wording.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import cli
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.providers import CLIProviders, ProviderError
from agent_harness.sandbox import Boundary, config_dir_conflict, host_private_paths
from agent_harness.store import Store

SKILL = Path(__file__).resolve().parent.parent / "skills" / "trypulacion" / "SKILL.md"


def patched_env(**extra):
    """Controller environment with Orca/config-dir variables removed (patch
    with clear=True so absent keys are truly unset), then fixtures applied."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ORCA_") and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")}
    env.update(extra)
    return env, {"clear": True}


class ConfigDirConflictTests(unittest.TestCase):
    """The pure path check: equality, nesting, symlinks, no prefix mistakes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.private = self.root / "orca-data"
        self.private.mkdir()
        (self.private / "codex-runtime-home" / "home").mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_equality_and_nesting_conflict(self):
        inside = self.private / "codex-runtime-home" / "home"
        for provider, variable, value in (("codex", "CODEX_HOME", inside),
                                          ("codex", "CODEX_HOME", self.private),
                                          ("claude", "CLAUDE_CONFIG_DIR", self.private / "claude-profiles")):
            found = config_dir_conflict(provider, {variable: str(value)}, [self.private])
            self.assertEqual(found, (variable, value, self.private), variable)

    def test_outside_and_sibling_paths_are_not_conflicts(self):
        outside = self.root / "codex-home"
        outside.mkdir()
        sibling = self.root / "orca-data-sibling"  # shares the string prefix only
        sibling.mkdir()
        for value in (outside, sibling, self.root):
            self.assertIsNone(config_dir_conflict("codex", {"CODEX_HOME": str(value)}, [self.private]), value)
        self.assertIsNone(config_dir_conflict("claude", {"CLAUDE_CONFIG_DIR": str(sibling)}, [self.private]))

    def test_symlinks_are_resolved_before_comparing(self):
        link = self.root / "codex-link"
        link.symlink_to(self.private / "codex-runtime-home" / "home", target_is_directory=True)
        found = config_dir_conflict("codex", {"CODEX_HOME": str(link)}, [self.private])
        self.assertEqual(found[0], "CODEX_HOME")
        self.assertEqual(found[1], (self.private / "codex-runtime-home" / "home"))
        elsewhere = self.root / "plain-home"
        elsewhere.mkdir()
        safe = self.root / "safe-link"
        safe.symlink_to(elsewhere, target_is_directory=True)
        self.assertIsNone(config_dir_conflict("codex", {"CODEX_HOME": str(safe)}, [self.private]))

    def test_unset_empty_other_provider_and_unknown_are_ignored(self):
        self.assertIsNone(config_dir_conflict("codex", {}, [self.private]))
        self.assertIsNone(config_dir_conflict("codex", {"CODEX_HOME": ""}, [self.private]))
        self.assertIsNone(config_dir_conflict("codex", None, [self.private]))
        # Only the chosen provider's variable is read (launch checks one).
        self.assertIsNone(config_dir_conflict("codex", {"CLAUDE_CONFIG_DIR": str(self.private)}, [self.private]))
        self.assertIsNone(config_dir_conflict("claude", {"CODEX_HOME": str(self.private)}, [self.private]))
        self.assertIsNone(config_dir_conflict("zai", {"CODEX_HOME": str(self.private)}, [self.private]))

    def test_host_private_paths_feed_the_check_and_missing_folders_do_not(self):
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private))):
            self.assertEqual(host_private_paths(), [self.private])
            found = config_dir_conflict("codex", {"CODEX_HOME": str(self.private / "codex-runtime-home" / "home")})
            self.assertEqual(found[0], "CODEX_HOME")
        missing = self.root / "not-there"
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(missing))):
            self.assertEqual(host_private_paths(), [])
            # A config dir under a nonexistent host folder yields no restriction.
            self.assertIsNone(config_dir_conflict("codex", {"CODEX_HOME": str(missing / "home")}))


class SupervisorLaunchTests(unittest.TestCase):
    """Fake providers: the chosen supervisor refuses before Popen; everything
    else keeps launching."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.store = Store(self.root / "runtime")
        self.cfg = Config()
        self.provider = CLIProviders(self.cfg, self.store)
        self.private = self.root / "orca-data"
        (self.private / "codex-runtime-home" / "home").mkdir(parents=True)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.marker = self.root / "ran.txt"
        # A fake codex CLI: proves it ran, answers like a finished codex turn,
        # and implements the metadata protocol the manager preflight measures
        # (an effective-state features listing, so an override really flips a
        # row instead of the fixture echoing defaults, and the measured
        # `debug prompt-input` sandbox-policy rendering: a config sandbox_mode
        # shows through unless a -c override — default_permissions with a
        # filesystem table, or sandbox_mode itself — neutralizes it).
        fake = self.root / "fake-codex"
        fake.write_text("#!/usr/bin/env python3\n"
                        "import json, os, sys\n"
                        "args = sys.argv[1:]\n"
                        "if args == ['--version']:\n"
                        "    print('codex-cli 0.166.0')\n"
                        "elif args[:2] == ['features', 'list']:\n"
                        "    disabled = {args[i + 1] for i, a in enumerate(args) if a == '--disable'}\n"
                        "    print('code_mode_host stable', 'false' if 'code_mode_host' in disabled else 'true')\n"
                        "    print('multi_agent stable', 'false' if 'multi_agent' in disabled else 'true')\n"
                        "elif args[:2] == ['debug', 'prompt-input']:\n"
                        "    import tomllib\n"
                        "    mode = 'workspace-write'\n"
                        "    home = os.environ.get('CODEX_HOME')\n"
                        "    if home:\n"
                        "        try:\n"
                        "            with open(os.path.join(home, 'config.toml'), 'rb') as file:\n"
                        "                mode = tomllib.load(file).get('sandbox_mode', mode)\n"
                        "        except (OSError, ValueError):\n"
                        "            pass\n"
                        "    overrides = {args[i + 1].split('=', 1)[0]: args[i + 1].split('=', 1)[1]\n"
                        "                for i, a in enumerate(args) if a == '-c' and i + 1 < len(args)\n"
                        "                and '=' in args[i + 1]}\n"
                        "    if 'sandbox_mode' in overrides:\n"
                        "        mode = overrides['sandbox_mode'].strip(chr(34))\n"
                        "    elif 'default_permissions' in overrides:\n"
                        "        if not any(k.startswith('permissions.') and k.endswith('.filesystem')\n"
                        "                   for k in overrides):\n"
                        "            sys.exit(1)\n"
                        "        mode = 'workspace-write'\n"
                        "    print(json.dumps([{'type': 'environment',\n"
                        "                       'text': '`sandbox_mode` is `' + mode + '`: (rendered policy)'}]))\n"
                        "else:\n"
                        f"    open({str(self.marker)!r}, 'w').write('ran')\n"
                        "    sys.stdin.read()\n"
                        "    from pathlib import Path\n"
                        "    Path(args[args.index('--output-last-message') + 1]).write_text('{\"ok\":true}')\n"
                        "    print(json.dumps({'type': 'turn.completed'}))\n")
        fake.chmod(0o700)
        self.cfg.codex_bin = str(fake)
        self.cfg.claude_bin = str(fake)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def boundary(self):
        return Boundary(self.root, self.scratch, job="job-a8", scratch_root=self.scratch)

    def manager(self, provider):
        return self.provider.invoke(provider, "manager", "high", "inspect", self.root,
                                    model="chosen-model", boundary=self.boundary())

    def test_codex_supervisor_with_conflicting_codex_home_refuses_before_launch(self):
        inside = self.private / "codex-runtime-home" / "home"
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CODEX_HOME=str(inside))):
            with self.assertRaisesRegex(ProviderError, "CODEX_HOME") as caught:
                self.manager("codex")
        message = str(caught.exception)
        self.assertIn(str(inside), message)
        self.assertIn(str(self.private), message)
        self.assertIn("unreadable", message)
        self.assertFalse(self.marker.exists(), "the refused provider must never be launched")

    def test_claude_supervisor_with_conflicting_claude_config_dir_refuses(self):
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CLAUDE_CONFIG_DIR=str(self.private / "claude-profiles"))):
            with self.assertRaisesRegex(ProviderError, "CLAUDE_CONFIG_DIR"):
                self.manager("claude")
        self.assertFalse(self.marker.exists())

    def test_symlinked_config_dir_into_private_folder_refuses(self):
        link = self.root / "codex-link"
        link.symlink_to(self.private / "codex-runtime-home" / "home", target_is_directory=True)
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CODEX_HOME=str(link))):
            with self.assertRaisesRegex(ProviderError, "CODEX_HOME"):
                self.manager("codex")
        self.assertFalse(self.marker.exists())

    def test_relative_config_dir_uses_the_supervisors_working_directory(self):
        inside = self.private / "codex-runtime-home" / "home"
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CODEX_HOME=str(inside.relative_to(self.root)))):
            with self.assertRaisesRegex(ProviderError, "CODEX_HOME"):
                self.manager("codex")
        self.assertFalse(self.marker.exists())

    def test_allowed_config_dir_and_irrelevant_other_provider_continue(self):
        allowed = self.root / "readable-home"
        allowed.mkdir()
        # An allowed CODEX_HOME launches; the other provider's conflicting
        # variable is irrelevant to a codex launch.
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CODEX_HOME=str(allowed),
                                                      CLAUDE_CONFIG_DIR=str(self.private / "claude-profiles"))):
            self.assertEqual(json.loads(self.manager("codex")), {"ok": True})
        self.assertTrue(self.marker.exists())

    def test_missing_host_folder_yields_no_restriction(self):
        missing = self.root / "not-there"
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(missing),
                                                      CODEX_HOME=str(missing / "codex-home"))):
            self.assertEqual(json.loads(self.manager("codex")), {"ok": True})
        self.assertTrue(self.marker.exists())


class DoctorReportTests(unittest.TestCase):
    """doctor lists both config-dir variables plainly and fails only when a
    launchable provider is blocked."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.private = self.root / "orca-data"
        (self.private / "codex-runtime-home" / "home").mkdir(parents=True)
        self.cfg = Config()
        for binary in ("codex_bin", "claude_bin", "pi_bin"):
            setattr(self.cfg, binary, "/usr/bin/true")
        self.cfg.save(self.home / "config.json")

    def tearDown(self):
        self.temp.cleanup()

    def doctor(self, *flags):
        output, error = io.StringIO(), io.StringIO()
        code = None
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            try:
                cli.main(["--home", str(self.home), "doctor", *flags])
            except SystemExit as exit_request:
                code = exit_request.code
        return code, output.getvalue(), error.getvalue()

    def test_conflicting_variable_is_reported_and_fails_doctor(self):
        inside = self.private / "codex-runtime-home" / "home"
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CODEX_HOME=str(inside))):
            code, out, err = self.doctor()
        self.assertEqual(code, 1)
        self.assertIn("Supervisor configuration is unreadable", err)
        report = json.loads(out)["supervisor_config"]
        self.assertTrue(report["CODEX_HOME"]["blocked"])
        self.assertEqual(report["CODEX_HOME"]["path"], str(inside))
        self.assertEqual(report["CODEX_HOME"]["private"], str(self.private))
        self.assertIn("CODEX_HOME resolves inside", report["CODEX_HOME"]["detail"])
        self.assertFalse(report["CLAUDE_CONFIG_DIR"].get("blocked", False))

    def test_conflict_on_an_unused_provider_is_listed_but_does_not_fail(self):
        # Supervisor claude with no failover: a blocked CODEX_HOME is reported
        # plainly, yet doctor passes because this profile never launches codex.
        self.cfg.failover = None
        self.cfg.save(self.home / "config.json")
        with mock.patch.dict(os.environ, *patched_env(ORCA_USER_DATA_PATH=str(self.private),
                                                      CODEX_HOME=str(self.private / "codex-home"))):
            code, out, _ = self.doctor()
        self.assertNotEqual(code, 1)
        report = json.loads(out)["supervisor_config"]
        self.assertTrue(report["CODEX_HOME"]["blocked"])
        self.assertFalse(report["CLAUDE_CONFIG_DIR"].get("blocked", False))

    def test_clean_environment_reports_both_variables_without_conflict(self):
        with mock.patch.dict(os.environ, *patched_env()):
            code, out, _ = self.doctor()
        self.assertNotEqual(code, 1)
        report = json.loads(out)["supervisor_config"]
        self.assertEqual(sorted(report), ["CLAUDE_CONFIG_DIR", "CODEX_HOME"])
        self.assertFalse(any(entry.get("blocked") for entry in report.values()))

    def test_failed_sandbox_check_fails_doctor(self):
        with mock.patch.dict(os.environ, *patched_env()), \
                mock.patch.object(cli.WorkerCalls, "self_test", return_value={"ok": False}):
            code, _, err = self.doctor("--sandbox")
        self.assertEqual(code, 1)
        self.assertIn("write boundary did not hold", err)


class SkillTextRegressionTests(unittest.TestCase):
    def test_skill_has_no_paseo_permission_mode_text(self):
        text = SKILL.read_text()
        for phrase in ("Paseo", "PASEO", "Accept File Edits", "Always Ask", "Default Permissions"):
            self.assertNotIn(phrase, text, phrase)
        # The current authority section states the Orca surface accurately.
        self.assertIn("Orca", text)
        self.assertIn("no permission-mode choice", text)


if __name__ == "__main__":
    unittest.main()
