"""Item 7b: the install story — profile and state under the user's home.

The default profile directory is resolved in one place
(:mod:`agent_harness.paths`): an explicit ``--home`` always wins, then
``TRYPULACION_HOME``, then the checkout's ``manager/`` when it holds a
config.json (the development setup, unchanged), and otherwise the user's
``~/.config/trypulacion/`` with runtime state under
``~/.local/state/trypulacion/`` so a ``pipx install`` works without a
checkout. ``init`` creates the user profile; ``doctor`` reports which
profile and state directory are in use and why.

Every test pins HOME, XDG_CONFIG_HOME and XDG_STATE_HOME at temporary
folders, clears TRYPULACION_HOME and points the checkout probe at a
scratch checkout, so nothing here ever reads or writes the real home or
this repository's own manager/ directory. The launcher tests run a copied
tree in a temporary folder for the same reason: the real checkout's
manager/config.json must never be the one a test resolves.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import cli
from agent_harness.config import Config
from agent_harness.store import Store

#: The repository root (this file is <root>/tests/test_install_story.py).
ROOT = Path(__file__).resolve().parents[1]


class InstallStoryTestCase(unittest.TestCase):
    """Temporary HOME/XDG variables, no TRYPULACION_HOME, scratch checkout."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.config_home = self.root / "xdg-config"
        self.state_home = self.root / "xdg-state"
        for path in (self.home, self.config_home, self.state_home, self.root / "cwd"):
            path.mkdir()
        # The scratch checkout the resolver probes: empty until a test adds
        # manager/config.json, so the default is always the user home here.
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.pin_env()
        probe = mock.patch("agent_harness.paths.checkout_root", lambda: self.checkout)
        probe.start()
        self.addCleanup(probe.stop)

    def pin_env(self):
        """Pin HOME/XDG at the temporary folders and clear TRYPULACION_HOME."""
        values = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.config_home),
                  "XDG_STATE_HOME": str(self.state_home)}
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = os.environ.pop("TRYPULACION_HOME", None)
        if saved is not None:
            self.addCleanup(lambda: os.environ.__setitem__("TRYPULACION_HOME", saved))

    def user_profile(self):
        return self.config_home / "trypulacion"

    def user_state(self):
        return self.state_home / "trypulacion"

    def write_profile(self, folder, refresh=None, bins=True):
        """A minimal working profile in folder, optionally with a distinctive
        manager_cache_refresh_seconds (the value `worker wait --help` names)."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        cfg = Config()
        if refresh is not None:
            cfg.manager_cache_refresh_seconds = refresh
        if bins:
            for binary in ("codex_bin", "claude_bin", "pi_bin"):
                setattr(cfg, binary, "/usr/bin/true")
        cfg.save(folder / "config.json")
        return folder

    def run_cli(self, *argv):
        """cli.main with no --home, from a neutral cwd; (code, stdout, stderr)."""
        out, err, code = io.StringIO(), io.StringIO(), 0
        with contextlib.ExitStack() as stack:
            def open_store(root):
                store = Store(root)
                stack.callback(store.db.close)
                return store

            stack.enter_context(mock.patch.object(cli, "Store", side_effect=open_store))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            stack.enter_context(contextlib.chdir(self.root / "cwd"))
            try:
                cli.main(list(argv))
            except SystemExit as exit_request:
                code = exit_request.code
        return code, out.getvalue(), err.getvalue()


class ResolverOrderTests(InstallStoryTestCase):
    def test_an_explicit_home_wins_over_env_and_checkout(self):
        from agent_harness import paths
        self.write_profile(self.checkout / "manager", refresh=1800)
        os.environ["TRYPULACION_HOME"] = str(self.write_profile(self.root / "envp"))
        location = paths.resolve_profile_location(Path("/an/explicit/home"))
        self.assertEqual(location.source, "flag")
        self.assertEqual(location.home, Path("/an/explicit/home"))
        self.assertEqual(paths.state_root(Path("/an/explicit/home")),
                         Path("/an/explicit/home/.runtime"))

    def test_agent_manager_home_wins_over_the_checkout(self):
        from agent_harness import paths
        self.write_profile(self.checkout / "manager", refresh=1800)
        env_home = self.write_profile(self.root / "envp")
        os.environ["TRYPULACION_HOME"] = str(env_home)
        location = paths.resolve_profile_location()
        self.assertEqual(location.source, "env")
        self.assertEqual(location.home, env_home)
        self.assertEqual(location.state, env_home / ".runtime")

    def test_the_checkout_manager_directory_with_a_config_json(self):
        from agent_harness import paths
        manager = self.write_profile(self.checkout / "manager")
        location = paths.resolve_profile_location()
        self.assertEqual(location.source, "checkout")
        self.assertEqual(location.home, manager)
        self.assertEqual(location.state, manager / ".runtime")

    def test_without_a_checkout_profile_the_user_home_is_used(self):
        from agent_harness import paths
        location = paths.resolve_profile_location()
        self.assertEqual(location.source, "user")
        self.assertEqual(location.home, self.user_profile())
        self.assertEqual(location.state, self.user_state())

    def test_an_empty_agent_manager_home_is_unset(self):
        from agent_harness import paths
        os.environ["TRYPULACION_HOME"] = ""
        self.write_profile(self.checkout / "manager")
        self.assertEqual(paths.resolve_profile_location().source, "checkout")

    def test_the_user_profile_state_lives_under_the_xdg_state_root(self):
        from agent_harness import paths
        self.assertEqual(paths.state_root(self.user_profile()), self.user_state())
        self.assertEqual(paths.state_root(self.checkout / "manager"),
                         self.checkout / "manager" / ".runtime")

    def test_relative_xdg_variables_are_ignored(self):
        from agent_harness import paths
        os.environ["XDG_CONFIG_HOME"] = "relative-config"
        os.environ["XDG_STATE_HOME"] = "relative-state"
        self.assertEqual(paths.user_profile_root(), self.home / ".config" / "trypulacion")
        self.assertEqual(paths.user_state_root(), self.home / ".local" / "state" / "trypulacion")

    def test_without_xdg_variables_the_dot_config_default_holds(self):
        from agent_harness import paths
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_CONFIG_HOME")
            os.environ.pop("XDG_STATE_HOME")
            self.assertEqual(paths.user_profile_root(), self.home / ".config" / "trypulacion")
            self.assertEqual(paths.user_state_root(),
                             self.home / ".local" / "state" / "trypulacion")


class MainResolutionTests(InstallStoryTestCase):
    def test_init_creates_the_user_profile_and_its_state(self):
        code, out, err = self.run_cli("init")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Initialized {self.user_state()}", out)
        self.assertTrue((self.user_profile() / "config.json").is_file())
        self.assertTrue((self.user_state() / "state.sqlite3").is_file())
        self.assertFalse((self.checkout / "manager").exists())

    def test_a_missing_user_profile_for_other_commands_names_init(self):
        code, out, err = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("Missing", err)
        self.assertIn(str(self.user_profile() / "config.json"), err)
        self.assertIn("init", err)
        self.assertFalse(self.user_profile().exists())

    def test_an_env_profile_keeps_its_state_under_itself(self):
        env_home = self.write_profile(self.root / "envp")
        os.environ["TRYPULACION_HOME"] = str(env_home)
        code, out, err = self.run_cli("init")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue((env_home / ".runtime" / "state.sqlite3").is_file())
        self.assertFalse(self.user_profile().exists())
        self.assertFalse(self.user_state().exists())

    def test_an_explicit_home_wins_in_main(self):
        flag = self.write_profile(self.root / "flag", refresh=1800)
        os.environ["TRYPULACION_HOME"] = str(self.write_profile(self.root / "envp", refresh=900))
        self.write_profile(self.checkout / "manager", refresh=600)
        code, out, err = self.run_cli("--home", str(flag), "worker", "wait", "--help")
        self.assertEqual(code, 0)
        self.assertIn("manager_cache_refresh_seconds (1800;", out)

    def test_the_checkout_profile_resolves_exactly_as_before(self):
        self.write_profile(self.checkout / "manager", refresh=1800)
        code, out, err = self.run_cli("worker", "wait", "--help")
        self.assertEqual(code, 0)
        self.assertIn("manager_cache_refresh_seconds (1800;", out)
        self.assertNotIn("(3480;", out)

    def test_main_reads_the_env_profile_without_home(self):
        os.environ["TRYPULACION_HOME"] = str(self.write_profile(self.root / "envp", refresh=900))
        self.write_profile(self.checkout / "manager", refresh=1800)
        code, out, err = self.run_cli("worker", "wait", "--help")
        self.assertEqual(code, 0)
        self.assertIn("manager_cache_refresh_seconds (900;", out)


class DoctorProfileTests(InstallStoryTestCase):
    def doctor(self, *argv):
        code, out, err = self.run_cli(*argv)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def controlled_doctor(self, profile, binaries):
        binary_dir = self.root / "bin"
        binary_dir.mkdir(exist_ok=True)
        for binary in binary_dir.iterdir():
            binary.unlink()
        for name in binaries:
            binary = binary_dir / name
            binary.write_text("#!/bin/sh\nexit 1\n" if name == "git" else "#!/bin/sh\necho '2.1.331'\n")
            binary.chmod(0o755)
        self.user_profile().mkdir(parents=True, exist_ok=True)
        (self.user_profile() / "config.json").write_text(json.dumps(profile))
        which = shutil.which
        with mock.patch.dict(os.environ, {"PATH": str(binary_dir)}), \
                mock.patch("agent_harness.cli.shutil.which",
                           side_effect=lambda name: "/usr/bin/true" if name == "/usr/bin/sandbox-exec" else which(name)):
            return self.run_cli("doctor")

    def test_doctor_accepts_a_single_detected_cli(self):
        code, out, err = self.controlled_doctor({}, ("git", "claude"))
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertTrue(report["executables"]["claude"])
        self.assertIsNone(report["executables"]["codex"])
        self.assertIsNone(report["executables"]["pi"])
        self.assertIn("PASS", err)

    def test_doctor_requires_a_configured_fallback(self):
        profile = {"roles": {"worker": {"fallback": {"runtime": "codex", "model": "test", "effort": "high"}}}}
        code, out, err = self.controlled_doctor(profile, ("git", "claude"))
        self.assertEqual(code, 1)
        self.assertIsNone(json.loads(out)["executables"]["codex"])
        self.assertIn("codex", err)
        self.assertNotIn("pi", err)

    def test_doctor_requires_the_legacy_profiles_roles_and_fallback(self):
        from dataclasses import asdict
        from tests.profile_fixtures import LegacyConfig
        profile = asdict(LegacyConfig())
        code, out, err = self.controlled_doctor(profile, ("git", "claude"))
        self.assertEqual(code, 1)
        json.loads(out)
        self.assertIn("codex", err)
        self.assertIn("pi", err)
        self.assertNotIn("ocr", err)
        for missing, present in (("pi", ("git", "claude", "codex")),
                                 ("codex", ("git", "claude", "pi"))):
            code, _, err = self.controlled_doctor(profile, present)
            self.assertEqual(code, 1)
            self.assertIn(missing, err)
        code, _, err = self.controlled_doctor(profile, ("git", "claude", "codex", "pi"))
        self.assertEqual(code, 0, err)

    def test_doctor_requires_the_ocr_reviewer_and_jcode_fallback(self):
        for role, fragment, missing in (
                ("reviewer", {"runtime": "ocr", "model": "test", "effort": "high"}, "ocr"),
                ("manager", {"fallback": {"runtime": "jcode", "model": "glm-5.3-flash", "effort": "max"}}, "jcode")):
            with self.subTest(runtime=missing):
                code, out, err = self.controlled_doctor({"roles": {role: fragment}}, ("git", "claude"))
                self.assertEqual(code, 1, err)
                json.loads(out)
                self.assertIn(missing, err)

    def test_doctor_uses_project_roles_when_jcode_is_overridden(self):
        project_config = self.root / "cwd" / ".trypulacion"
        project_config.mkdir()
        (project_config / "config.json").write_text(json.dumps({"roles": {"worker": {"runtime": "claude"}}}))
        code, out, err = self.controlled_doctor({"roles": {"worker": {"runtime": "jcode"}}}, ("git", "claude"))
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["jcode"]["selected"])

    def test_doctor_reports_missing_cli_selected_only_by_project(self):
        project_config = self.root / "cwd" / ".trypulacion"
        project_config.mkdir()
        (project_config / "config.json").write_text(json.dumps({"roles": {
            "worker": {"runtime": "claude"}, "manager": {"runtime": "claude"}}}))
        code, out, err = self.controlled_doctor({}, ("git",))
        self.assertEqual(code, 1)
        self.assertTrue(out, err)
        self.assertIsNone(json.loads(out)["executables"]["claude"])
        self.assertIn("claude", err)

    def test_doctor_names_all_missing_clis_when_selected_jcode_is_unusable(self):
        profile = {"roles": {"worker": {"runtime": "jcode"}, "manager": {
            "fallback": {"runtime": "codex", "model": "test", "effort": "high"}}}}
        code, out, err = self.controlled_doctor(profile, ("git", "claude"))
        self.assertEqual(code, 1)
        json.loads(out)
        self.assertIn("jcode", err)
        self.assertIn("codex", err)

    def test_doctor_summary_is_on_stderr_and_stdout_remains_json(self):
        self.write_profile(self.user_profile())
        code, out, err = self.run_cli("doctor")
        self.assertEqual(code, 0, err)
        self.assertIsInstance(json.loads(out), dict)
        self.assertIn("PASS", err)
        self.assertIn("login", err.lower())
        # Exactly one summary line; ResourceWarnings from earlier tests may share stderr.
        self.assertEqual(len([l for l in err.splitlines() if l.startswith(("PASS", "FAIL"))]), 1, err)

    def test_doctor_missing_executable_summary_names_it(self):
        self.write_profile(self.user_profile())
        original = shutil.which
        with mock.patch("agent_harness.cli.shutil.which", side_effect=lambda name: None if name == "git" else original(name)):
            code, out, err = self.run_cli("doctor")
        self.assertEqual(code, 1)
        json.loads(out)
        self.assertIn("git", err.lower())
        self.assertIn("login", err.lower())
        # Exactly one summary line; ResourceWarnings from earlier tests may share stderr.
        self.assertEqual(len([l for l in err.splitlines() if l.startswith(("PASS", "FAIL"))]), 1, err)

    def test_doctor_names_the_checkout_profile_and_how_to_move_it(self):
        manager = self.write_profile(self.checkout / "manager")
        location = self.doctor("doctor")["profile_location"]
        self.assertEqual(location["source"], "checkout")
        self.assertEqual(location["home"], str(manager))
        self.assertEqual(location["state"], str(manager / ".runtime"))
        self.assertIn("migration", location)
        self.assertIn("copy config.json", location["migration"])
        self.assertIn(str(self.user_profile()), location["migration"])

    def test_doctor_names_the_user_profile_without_a_migration_line(self):
        self.write_profile(self.user_profile())
        location = self.doctor("doctor")["profile_location"]
        self.assertEqual(location["source"], "user")
        self.assertEqual(location["home"], str(self.user_profile()))
        self.assertEqual(location["state"], str(self.user_state()))
        self.assertNotIn("migration", location)

    def test_doctor_names_the_env_profile(self):
        env_home = self.write_profile(self.root / "envp")
        os.environ["TRYPULACION_HOME"] = str(env_home)
        location = self.doctor("doctor")["profile_location"]
        self.assertEqual(location["source"], "env")
        self.assertEqual((location["home"], location["state"]),
                         (str(env_home), str(env_home / ".runtime")))

    def test_doctor_names_an_explicit_home(self):
        flag = self.write_profile(self.root / "flag")
        location = self.doctor("--home", str(flag), "doctor")["profile_location"]
        self.assertEqual(location["source"], "flag")
        self.assertEqual(location["home"], str(flag))


class ScratchCheckoutTestCase(InstallStoryTestCase):
    """A copied harness tree the launcher and `python -m` resolve against.

    The copy keeps the real checkout's manager/config.json out of the
    resolution: the resolver's checkout probe sees only what a test puts
    into the scratch tree.
    """

    def setUp(self):
        super().setUp()
        self.scratch = self.root / "scratch"
        shutil.copytree(ROOT / "agent_harness", self.scratch / "agent_harness",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        bin_dir = self.scratch / "skills" / "trypulacion" / "bin"
        bin_dir.mkdir(parents=True)
        launcher = bin_dir / "trypulacion"
        shutil.copy2(ROOT / "skills" / "trypulacion" / "bin" / "trypulacion", launcher)
        launcher.chmod(0o755)
        self.launcher = launcher

    def run_in(self, argv, cwd, env_extra=None):
        env = {**os.environ, "HOME": str(self.home),
               "XDG_CONFIG_HOME": str(self.config_home), "XDG_STATE_HOME": str(self.state_home)}
        env.pop("TRYPULACION_HOME", None)
        for name, value in (env_extra or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = str(value)
        return subprocess.run([sys.executable, *argv], capture_output=True, text=True,
                              timeout=180, cwd=str(cwd), env=env)

    def run_launcher(self, *argv, env_extra=None):
        return self.run_in([str(self.launcher), *argv], self.scratch, env_extra=env_extra)


class LauncherTests(ScratchCheckoutTestCase):
    def test_run_py_reports_actual_profile_source(self):
        manager = self.write_profile(self.scratch / "manager")
        shutil.copy2(ROOT / "manager" / "run.py", manager / "run.py")
        result = self.run_in([str(manager / "run.py"), "doctor"], self.scratch)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["profile_location"]["source"], "checkout")
        env_home = self.write_profile(self.root / "envp")
        result = self.run_in([str(manager / "run.py"), "doctor"], self.scratch,
                             {"TRYPULACION_HOME": env_home})
        self.assertEqual(json.loads(result.stdout)["profile_location"]["source"], "env")

    def test_the_launcher_resolves_the_checkout_profile_as_before(self):
        self.write_profile(self.scratch / "manager", refresh=1800)
        result = self.run_launcher("worker", "wait", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("manager_cache_refresh_seconds (1800;", result.stdout)
        self.assertFalse(self.user_profile().exists())

    def test_the_env_variable_wins_for_the_launcher(self):
        self.write_profile(self.scratch / "manager", refresh=1800)
        env_home = self.write_profile(self.root / "envp", refresh=900)
        result = self.run_launcher("worker", "wait", "--help",
                                   env_extra={"TRYPULACION_HOME": env_home})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("manager_cache_refresh_seconds (900;", result.stdout)

    def test_the_launcher_falls_back_to_the_user_home(self):
        code = self.run_launcher("init")
        self.assertEqual(code.returncode, 0, code.stderr)
        self.assertTrue((self.user_profile() / "config.json").is_file())
        self.assertTrue((self.user_state() / "state.sqlite3").is_file())
        helped = self.run_launcher("worker", "wait", "--help")
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("manager_cache_refresh_seconds (3480;", helped.stdout)

    def test_python_dash_m_resolves_the_same_tree(self):
        self.write_profile(self.scratch / "manager", refresh=1800)
        result = self.run_in(["-m", "agent_harness", "worker", "wait", "--help"], self.scratch)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("manager_cache_refresh_seconds (1800;", result.stdout)

    def test_the_launcher_passes_the_argv_to_the_resolver(self):
        text = (ROOT / "skills" / "trypulacion" / "bin" / "trypulacion").read_text()
        self.assertIn("main(sys.argv[1:])", text)


class ConsoleScriptTests(unittest.TestCase):
    def test_pyproject_declares_the_trypulacion_console_script_and_the_deprecated_alias(self):
        import tomllib
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["name"], "trypulacion")
        self.assertEqual(project.get("scripts", {}).get("trypulacion"),
                         "agent_harness.cli:main",
                         "pipx install . must provide the same main as the launcher")
        self.assertEqual(project.get("scripts", {}).get("agent-manager"),
                         "agent_harness.cli:main", "the deprecated alias runs the same main")


class InstallDocsTests(unittest.TestCase):
    def test_readme_quickstart_teaches_the_pipx_path(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("pipx install", readme)
        self.assertIn("~/.config/trypulacion", readme)
        self.assertIn("~/.local/state/trypulacion", readme)

    def test_development_keeps_the_checkout_profile(self):
        development = (ROOT / "docs" / "DEVELOPMENT.md").read_text(encoding="utf-8")
        self.assertIn("manager/config.json", development)
        self.assertIn("TRYPULACION_HOME", development)


if __name__ == "__main__":
    unittest.main()
