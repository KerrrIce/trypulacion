"""Publish 3: the public name is ``trypulacion``; the former ``agent-manager``
names stay honoured as fallbacks (spec: .docs/specs/publish-3-rename-trypulacion.md).

Covered here, each with its fallback:
- ``TRYPULACION_HOME`` (``AGENT_MANAGER_HOME`` still honoured when unset);
- ``~/.config/trypulacion/`` and ``~/.local/state/trypulacion/`` (the former
  ``agent-manager`` folders are used while only they exist, and ``doctor``
  says so in one line);
- ``~/Library/Caches/trypulacion/``;
- ``<project>/.trypulacion/`` for the project configuration and checks (the
  former ``.agent-manager/`` files are read while the new ones do not exist;
  both are protected and kept out of git);
- the skill link and the hook entries: an old-name link or entry that points
  at this harness is replaced, never duplicated, and ``uninstall-*`` remove
  both names; both marker strings are recognised.

Every test pins HOME and the XDG variables at temporary folders and clears
both home variables, so nothing here reads or writes the real home.
"""
import contextlib
import io
import json
import os
import shlex
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness import cli, hook_install, paths
from agent_harness import skill as skill_module
from agent_harness.config import project_config_path
from agent_harness.folder import Folder
from agent_harness.hook_install import (
    HOOK_SCRIPT,
    LEGACY_MARKER,
    MARKER,
    hook_command,
    hook_files,
    install_hooks,
    is_marked,
    uninstall_hooks,
)
from agent_harness.skill import install_skill, skill_targets, uninstall_skill
from tests.profile_fixtures import LegacyConfig

ROOT = Path(__file__).resolve().parents[1]


def pinned_home(test_case):
    """A temporary HOME with XDG folders, both home variables cleared."""
    temp = tempfile.TemporaryDirectory()
    test_case.addCleanup(temp.cleanup)
    root = Path(temp.name).resolve()
    home = root / "home"
    values = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
              "XDG_STATE_HOME": str(home / ".local" / "state")}
    for folder in (values["XDG_CONFIG_HOME"], values["XDG_STATE_HOME"]):
        Path(folder).mkdir(parents=True)
    patcher = mock.patch.dict(os.environ, values)
    patcher.start()
    test_case.addCleanup(patcher.stop)
    for name in ("TRYPULACION_HOME", "AGENT_MANAGER_HOME", "AGENT_MANAGER_JOB"):
        saved = os.environ.pop(name, None)
        if saved is not None:
            test_case.addCleanup(os.environ.__setitem__, name, saved)
    return root, home


def write_profile(folder):
    """A profile folder holding a config.json whose manager and worker are
    named (the former `Config()` default profile resolves them from PATH, which
    a clean runner without the agent CLIs cannot)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    LegacyConfig().save(folder / "config.json")
    return folder


class HomeVariableTests(unittest.TestCase):
    def setUp(self):
        self.root, self.home = pinned_home(self)
        probe = mock.patch("agent_harness.paths.checkout_root", lambda: self.root / "empty-checkout")
        probe.start()
        self.addCleanup(probe.stop)

    def test_trypulacion_home_names_the_profile(self):
        home = write_profile(self.root / "new")
        os.environ["TRYPULACION_HOME"] = str(home)
        location = paths.resolve_profile_location()
        self.assertEqual((location.source, location.home, location.state),
                         ("env", home, home / ".runtime"))
        self.assertEqual(location.why, "the TRYPULACION_HOME environment variable")

    def test_the_former_variable_is_still_honoured_and_named(self):
        home = write_profile(self.root / "old")
        os.environ["AGENT_MANAGER_HOME"] = str(home)
        location = paths.resolve_profile_location()
        self.assertEqual((location.source, location.home), ("env", home))
        self.assertIn("AGENT_MANAGER_HOME", location.why)
        self.assertIn("TRYPULACION_HOME", location.why)

    def test_the_new_variable_wins_when_both_are_set(self):
        new = write_profile(self.root / "new")
        old = write_profile(self.root / "old")
        os.environ["AGENT_MANAGER_HOME"] = str(old)
        os.environ["TRYPULACION_HOME"] = str(new)
        self.assertEqual(paths.resolve_profile_location().home, new)

    def test_an_empty_new_variable_means_unset(self):
        os.environ["TRYPULACION_HOME"] = ""
        old = write_profile(self.root / "old")
        os.environ["AGENT_MANAGER_HOME"] = str(old)
        self.assertEqual(paths.resolve_profile_location().home, old)

    def test_help_names_the_new_variable(self):
        text = cli.parser()._option_string_actions["--home"].help
        self.assertIn("TRYPULACION_HOME", text)
        self.assertIn("~/.config/trypulacion", text)


class ProfileFolderTests(unittest.TestCase):
    def setUp(self):
        self.root, self.home = pinned_home(self)
        probe = mock.patch("agent_harness.paths.checkout_root", lambda: self.root / "empty-checkout")
        probe.start()
        self.addCleanup(probe.stop)

    def test_the_user_folders_carry_the_new_name(self):
        location = paths.resolve_profile_location()
        self.assertEqual((location.source, location.home, location.state),
                         ("user", self.home / ".config" / "trypulacion",
                          self.home / ".local" / "state" / "trypulacion"))
        self.assertFalse(location.legacy)

    def test_the_former_folders_are_used_while_only_they_exist(self):
        old_home = write_profile(self.home / ".config" / "agent-manager")
        (self.home / ".local" / "state" / "agent-manager").mkdir(parents=True)
        location = paths.resolve_profile_location()
        self.assertEqual((location.home, location.state),
                         (old_home, self.home / ".local" / "state" / "agent-manager"))
        self.assertTrue(location.legacy)
        self.assertEqual(paths.state_root(old_home), self.home / ".local" / "state" / "agent-manager")

    def test_a_new_config_folder_wins_over_the_former_one(self):
        old_home = write_profile(self.home / ".config" / "agent-manager")
        new_home = write_profile(self.home / ".config" / "trypulacion")
        (self.home / ".local" / "state" / "agent-manager").mkdir(parents=True)
        location = paths.resolve_profile_location()
        self.assertEqual(location.home, new_home)
        self.assertNotEqual(location.home, old_home)
        self.assertEqual(location.state, self.home / ".local" / "state" / "agent-manager",
                         "the state folder falls back on its own")

    def test_init_runs_on_the_former_folders_while_they_exist(self):
        old_home = write_profile(self.home / ".config" / "agent-manager")
        (self.home / ".local" / "state" / "agent-manager").mkdir(parents=True)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["init"]) or 0
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn(str(self.home / ".local" / "state" / "agent-manager"), out.getvalue())
        self.assertFalse((self.home / ".config" / "trypulacion").exists())
        self.assertTrue((old_home / "config.json").is_file())

    def doctor(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["doctor"])
            except SystemExit as exc:
                if exc.code not in (0, 1):
                    self.fail(err.getvalue())
        return json.loads(out.getvalue()), err.getvalue()

    def test_doctor_names_the_former_folders_and_how_to_rename_them(self):
        write_profile(self.home / ".config" / "agent-manager")
        (self.home / ".local" / "state" / "agent-manager").mkdir(parents=True)
        report, _ = self.doctor()
        location = report["profile_location"]
        self.assertEqual(location["home"], str(self.home / ".config" / "agent-manager"))
        self.assertEqual(location["state"], str(self.home / ".local" / "state" / "agent-manager"))
        migration = location["migration"]
        self.assertEqual(len(migration.splitlines()), 1, "one line")
        self.assertIn(str(self.home / ".config" / "agent-manager"), migration)
        self.assertIn(str(self.home / ".config" / "trypulacion"), migration)
        self.assertIn(str(self.home / ".local" / "state" / "agent-manager"), migration)
        self.assertIn("nothing is moved automatically", migration)

    def test_doctor_has_no_migration_line_for_the_new_folders(self):
        write_profile(self.home / ".config" / "trypulacion")
        report, _ = self.doctor()
        self.assertNotIn("migration", report["profile_location"])
        self.assertEqual(report["profile_location"]["home"],
                         str(self.home / ".config" / "trypulacion"))

    def test_doctor_names_the_variable_that_was_used(self):
        home = write_profile(self.root / "old")
        os.environ["AGENT_MANAGER_HOME"] = str(home)
        report, _ = self.doctor()
        self.assertEqual(report["profile_location"]["source"], "env")
        self.assertIn("AGENT_MANAGER_HOME", report["profile_location"]["why"])


class CacheFolderTests(unittest.TestCase):
    def setUp(self):
        self.root, self.home = pinned_home(self)

    def test_the_cache_folder_carries_the_new_name(self):
        self.assertEqual(paths.cache_root(), self.home / "Library" / "Caches" / "trypulacion")

    def test_the_former_cache_folder_is_used_while_only_it_exists(self):
        (self.home / "Library" / "Caches" / "agent-manager").mkdir(parents=True)
        self.assertEqual(paths.cache_root(), self.home / "Library" / "Caches" / "agent-manager")
        (self.home / "Library" / "Caches" / "trypulacion").mkdir(parents=True)
        self.assertEqual(paths.cache_root(), self.home / "Library" / "Caches" / "trypulacion")


def git_repo(test_case, root):
    """A fresh Git repository at root with one commit."""
    import subprocess
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "README.md").write_text("project\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@localhost",
                    "commit", "-q", "-m", "initial"], check=True, capture_output=True)
    return repo


class ProjectFolderTests(unittest.TestCase):
    def setUp(self):
        self.root, self.home = pinned_home(self)
        self.repo = git_repo(self, self.root)

    def test_the_project_files_live_under_the_new_folder(self):
        self.assertEqual(project_config_path(self.repo), self.repo / ".trypulacion" / "config.json")
        (self.repo / ".trypulacion").mkdir()
        (self.repo / ".trypulacion" / "checks.json").write_text('{"checks": ["make test"]}')
        from agent_harness.worker import read_project_checks
        self.assertEqual(read_project_checks(self.repo), ["make test"])

    def test_the_former_project_config_is_read_while_the_new_one_is_absent(self):
        (self.repo / ".agent-manager").mkdir()
        (self.repo / ".agent-manager" / "config.json").write_text(
            json.dumps({"roles": {"worker": {"runtime": "claude"}}}))
        self.assertEqual(project_config_path(self.repo), self.repo / ".agent-manager" / "config.json")
        from agent_harness.config import effective_roles
        # The project file names the worker; the manager comes from the
        # explicit profile (never PATH detection, absent on a clean runner).
        roles = effective_roles(LegacyConfig(), project_root=self.repo)
        self.assertEqual(roles["worker"]["runtime"], "claude")
        (self.repo / ".trypulacion").mkdir()
        (self.repo / ".trypulacion" / "config.json").write_text("{}")
        self.assertEqual(project_config_path(self.repo), self.repo / ".trypulacion" / "config.json")

    def test_the_former_checks_file_is_read_while_the_new_one_is_absent(self):
        from agent_harness.worker import read_project_checks
        (self.repo / ".agent-manager").mkdir()
        (self.repo / ".agent-manager" / "checks.json").write_text('{"checks": ["make test"]}')
        self.assertEqual(read_project_checks(self.repo), ["make test"])
        (self.repo / ".trypulacion").mkdir()
        (self.repo / ".trypulacion" / "checks.json").write_text('{"checks": ["make lint"]}')
        self.assertEqual(read_project_checks(self.repo), ["make lint"])

    def test_both_project_files_are_protected(self):
        _, files = Folder(self.repo).protected()
        for name in (".trypulacion/config.json", ".trypulacion/checks.json",
                     ".agent-manager/config.json", ".agent-manager/checks.json"):
            self.assertIn(self.repo / name, files)

    def test_both_draft_folders_stay_out_of_git(self):
        folder = Folder(self.repo)
        (self.repo / ".agent-manager").mkdir()
        folder.exclude_drafts()
        text = (self.repo / ".git" / "info" / "exclude").read_text()
        self.assertEqual(text.count(".trypulacion/\n"), 1)
        self.assertEqual(text.count(".agent-manager/\n"), 1)
        folder.exclude_drafts()
        self.assertEqual((self.repo / ".git" / "info" / "exclude").read_text(), text)

    def test_a_fresh_repository_excludes_only_the_new_draft_folder(self):
        Folder(self.repo).exclude_drafts()
        text = (self.repo / ".git" / "info" / "exclude").read_text()
        self.assertIn(".trypulacion/\n", text)
        self.assertNotIn(".agent-manager", text)

    def test_the_former_exclude_header_is_recognised(self):
        exclude = self.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("# agent-manager stage drafts\n.agent-manager/\n")
        Folder(self.repo).exclude_drafts()
        text = exclude.read_text()
        self.assertEqual(text.count("stage drafts"), 1)
        self.assertEqual(text.count(".trypulacion/\n"), 1)

    def test_cleanup_protects_both_draft_folder_names(self):
        from agent_harness.worker import PROTECTED_DIR_NAMES
        self.assertIn(".trypulacion", PROTECTED_DIR_NAMES)
        self.assertIn(".agent-manager", PROTECTED_DIR_NAMES)


def checkout_layout(root):
    """A scratch checkout holding only the two skill bin folders, so a
    script path and its former spelling both resolve."""
    new = root / "checkout" / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
    new.parent.mkdir(parents=True)
    new.write_text("#!/usr/bin/python3\n")
    old = root / "checkout" / "skills" / "agent-manager" / "bin" / "agent-manager-hook"
    old.parent.mkdir(parents=True)
    old.write_text("#!/usr/bin/python3\n")
    return new, old


class SkillLinkTests(unittest.TestCase):
    def setUp(self):
        self.root, self.home = pinned_home(self)
        self.source = self.root / "checkout" / "skills" / "trypulacion"
        self.source.mkdir(parents=True)
        (self.source / "SKILL.md").write_text("# trypulacion\n")
        self.legacy_source = self.root / "checkout" / "skills" / "agent-manager"
        self.legacy_source.mkdir()
        (self.legacy_source / "SKILL.md").write_text("# agent-manager\n")
        self.targets = skill_targets(home=self.home)

    def test_targets_carry_the_new_name(self):
        self.assertEqual(skill_targets(home=self.home),
                         [self.home / ".claude" / "skills" / "trypulacion",
                          self.home / ".agents" / "skills" / "trypulacion"])

    def test_an_old_name_link_to_this_harness_is_replaced_never_duplicated(self):
        for target in self.targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.with_name("agent-manager").symlink_to(self.legacy_source)
        results = install_skill(self.targets, source=self.source)
        self.assertEqual([r["action"] for r in results], ["replaced", "replaced"])
        for target in self.targets:
            self.assertEqual(target.resolve(), self.source.resolve())
            self.assertFalse(os.path.lexists(target.with_name("agent-manager")),
                             "the old link is gone: one skill, one name")

    def test_a_dangling_old_name_link_still_counts_as_this_harness(self):
        import shutil
        shutil.rmtree(self.legacy_source)
        target = self.targets[0]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.with_name("agent-manager").symlink_to(self.legacy_source)
        self.assertEqual(install_skill(self.targets, source=self.source)[0]["action"], "replaced")
        self.assertTrue(target.is_symlink())
        self.assertFalse(os.path.lexists(target.with_name("agent-manager")))

    def test_replacement_dry_run_changes_nothing(self):
        target = self.targets[0]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.with_name("agent-manager").symlink_to(self.legacy_source)
        results = install_skill(self.targets, source=self.source, dry_run=True)
        self.assertEqual([r["action"] for r in results], ["would_replace", "would_link"])
        self.assertTrue(os.path.lexists(target.with_name("agent-manager")))
        self.assertFalse(os.path.lexists(target))

    def test_a_foreign_old_name_link_is_left_alone(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        target = self.targets[0]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.with_name("agent-manager").symlink_to(elsewhere)
        results = install_skill(self.targets, source=self.source)
        self.assertEqual(results[0]["action"], "linked")
        self.assertEqual(target.with_name("agent-manager").resolve(), elsewhere.resolve())

    def test_uninstall_removes_both_names(self):
        install_skill(self.targets, source=self.source)
        for target in self.targets:
            target.with_name("agent-manager").symlink_to(self.legacy_source)
        results = uninstall_skill(self.targets, source=self.source)
        self.assertEqual([r["action"] for r in results], ["removed", "removed"])
        for target in self.targets:
            self.assertFalse(os.path.lexists(target))
            self.assertFalse(os.path.lexists(target.with_name("agent-manager")))

    def test_uninstall_removes_an_old_name_link_alone(self):
        target = self.targets[0]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.with_name("agent-manager").symlink_to(self.legacy_source)
        results = uninstall_skill(self.targets, source=self.source)
        self.assertEqual(results[0]["action"], "removed")
        self.assertFalse(os.path.lexists(target.with_name("agent-manager")))

    def test_the_real_skill_source_is_the_new_directory(self):
        self.assertEqual(skill_module.SKILL_SOURCE, ROOT / "skills" / "trypulacion")
        self.assertTrue((skill_module.SKILL_SOURCE / "bin" / "trypulacion").is_file())


class HookEntryTests(unittest.TestCase):
    def setUp(self):
        self.root, self.home = pinned_home(self)
        self.script, self.legacy_script = checkout_layout(self.root)
        self.files = hook_files(home=self.home)

    def legacy_command(self, script, host, event):
        return ": " + LEGACY_MARKER + "; " + shlex.quote(str(script)) + " --host " + host + " " + event

    def marked(self, path):
        data = json.loads(Path(path).read_text())
        return [handler["command"] for groups in data.get("hooks", {}).values()
                for group in groups for handler in group.get("hooks", [])
                if is_marked(handler.get("command", ""))]

    def test_the_hook_script_and_marker_carry_the_new_name(self):
        self.assertEqual(HOOK_SCRIPT, ROOT / "skills" / "trypulacion" / "bin" / "trypulacion-hook")
        self.assertEqual(MARKER, "trypulacion-hook-form=1")
        self.assertEqual(LEGACY_MARKER, "agent-manager-hook-form=1")
        self.assertTrue(HOOK_SCRIPT.exists())
        self.assertTrue(os.access(HOOK_SCRIPT, os.X_OK))

    def test_both_markers_are_recognised(self):
        self.assertTrue(is_marked(hook_command(self.script, "claude", "SessionStart")))
        self.assertTrue(is_marked(self.legacy_command(self.script, "claude", "SessionStart")))
        self.assertFalse(is_marked("echo " + MARKER))
        self.assertFalse(is_marked("echo " + LEGACY_MARKER))

    def test_old_entries_of_this_harness_are_replaced_in_place(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        foreign = {"matcher": "Foreign", "hooks": []}
        document = {"hooks": {"SessionStart": [foreign, {"matcher": "startup|resume|clear|compact", "hooks": [
            {"type": "command", "timeout": 5,
             "command": self.legacy_command(self.legacy_script, "claude", "SessionStart")}]}]}}
        claude.write_text(json.dumps(document))
        results = install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "installed", "the other groups were missing")
        marked = self.marked(claude)
        self.assertTrue(all(MARKER in command for command in marked), marked)
        self.assertFalse(any(LEGACY_MARKER in command for command in marked))
        self.assertIn(str(self.script.resolve()), " ".join(marked))
        data = json.loads(claude.read_text())
        self.assertEqual(data["hooks"]["SessionStart"][0], foreign)
        self.assertEqual(data["hooks"]["SessionStart"][1]["matcher"], "startup|resume|clear|compact")
        self.assertTrue(list(claude.parent.glob("settings.json.bak-*")), "a backup precedes the change")

    def test_a_complete_old_install_is_reported_as_replaced(self):
        from agent_harness.hook_install import hook_groups
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        document = {"hooks": {}}
        for event, matcher in hook_groups("claude"):
            document["hooks"].setdefault(event, []).append(
                {"matcher": matcher, "hooks": [{"type": "command", "timeout": 5,
                                                "command": self.legacy_command(self.legacy_script, "claude", event)}]})
        claude.write_text(json.dumps(document))
        results = install_hooks([("claude", claude)], script=self.script, dry_run=True)
        self.assertEqual(results[0]["action"], "would_replace")
        self.assertIn("agent-manager-hook-form=1", claude.read_text())
        results = install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "replaced")
        self.assertNotIn(LEGACY_MARKER, claude.read_text())
        self.assertEqual(len(self.marked(claude)), len(hook_groups("claude")))
        self.assertEqual(install_hooks([("claude", claude)], script=self.script)[0]["action"],
                         "already_installed")

    def test_uninstall_removes_old_entries_too(self):
        for host, path in self.files:
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "timeout": 5,
                 "command": self.legacy_command(self.legacy_script, host, "PreToolUse")}]}]}}))
        results = uninstall_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["removed", "removed"])
        for _, path in self.files:
            self.assertEqual(self.marked(path), [])

    def test_an_old_entry_of_another_checkout_is_still_refused(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        other = self.root / "other-checkout" / "skills" / "agent-manager" / "bin" / "agent-manager-hook"
        claude.write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
            {"type": "command", "command": self.legacy_command(other, "claude", "SessionStart")}]}]}}))
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn(str(other), str(ctx.exception))
        self.assertIn(LEGACY_MARKER, claude.read_text(), "nothing changed")

    def legacy_jcode_install(self, path):
        """What the former release wrote: the old marker line and the old
        command (the current writer, the old marker and script)."""
        with mock.patch.object(hook_install, "MARKER", LEGACY_MARKER):
            install_hooks([("jcode", path)], script=self.legacy_script)
        self.assertIn("# " + LEGACY_MARKER, path.read_text())

    def test_jcode_old_marker_is_replaced(self):
        import tomllib
        path = self.home / ".jcode" / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text('[hooks]\nturn_end = "notify"\n')
        self.legacy_jcode_install(path)
        results = install_hooks([("jcode", path)], script=self.script)
        self.assertEqual(results[0]["action"], "replaced")
        text = path.read_text()
        self.assertIn("# " + MARKER + " ", text)
        self.assertNotIn(LEGACY_MARKER, text)
        self.assertIn(str(self.script.resolve()), text)
        self.assertIn('turn_end = "notify"', text)
        self.assertEqual(install_hooks([("jcode", path)], script=self.script)[0]["action"],
                         "already_installed")
        self.assertEqual(uninstall_hooks([("jcode", path)], script=self.script)[0]["action"], "removed")
        self.assertNotIn("pre_tool", tomllib.loads(path.read_text()).get("hooks", {}))

    def test_jcode_old_marker_is_uninstalled(self):
        path = self.home / ".jcode" / "config.toml"
        path.parent.mkdir(parents=True)
        self.legacy_jcode_install(path)
        self.assertEqual(uninstall_hooks([("jcode", path)], script=self.script)[0]["action"], "removed")
        self.assertNotIn(LEGACY_MARKER, path.read_text())

    def test_pi_old_extension_is_replaced_and_uninstalled(self):
        files = hook_files(claude=False, codex=False, pi=True, home=self.home)
        new_path = files[0][1]
        old_path = new_path.with_name("agent-manager.js")
        self.assertEqual(new_path.name, "trypulacion.js")
        new_path.parent.mkdir(parents=True)
        legacy_hook = hook_install.legacy_script(HOOK_SCRIPT)
        old_path.write_text(hook_install._pi_extension(legacy_hook, legacy=True))
        results = install_hooks(files, script=HOOK_SCRIPT)
        self.assertEqual(results[0]["action"], "replaced")
        self.assertTrue(new_path.is_file())
        self.assertFalse(old_path.exists(), "one extension, one name")
        self.assertIn(MARKER, new_path.read_text())
        # And a second run, with the old file put back by hand, still ends with one.
        old_path.write_text(hook_install._pi_extension(legacy_hook, legacy=True))
        self.assertEqual(uninstall_hooks(files, script=HOOK_SCRIPT)[0]["action"], "removed")
        self.assertFalse(new_path.exists())
        self.assertFalse(old_path.exists())

    def test_pi_former_copy_beside_a_current_one_is_removed_on_install(self):
        files = hook_files(claude=False, codex=False, pi=True, home=self.home)
        new_path = files[0][1]
        new_path.parent.mkdir(parents=True)
        install_hooks(files, script=HOOK_SCRIPT)
        old_path = new_path.with_name("agent-manager.js")
        old_path.write_text(hook_install._pi_extension(hook_install.legacy_script(HOOK_SCRIPT), legacy=True))
        results = install_hooks(files, script=HOOK_SCRIPT)
        self.assertEqual(results[0]["action"], "replaced")
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.is_file())

    def test_pi_foreign_old_extension_is_refused(self):
        files = hook_files(claude=False, codex=False, pi=True, home=self.home)
        new_path = files[0][1]
        new_path.parent.mkdir(parents=True)
        new_path.with_name("agent-manager.js").write_text("// someone else's extension\n")
        with self.assertRaises(ValueError):
            install_hooks(files, script=HOOK_SCRIPT)
        self.assertEqual(new_path.with_name("agent-manager.js").read_text(),
                         "// someone else's extension\n")
        self.assertFalse(new_path.exists())


class PackagingAndSkillTextTests(unittest.TestCase):
    def test_the_distribution_and_scripts_carry_the_new_name(self):
        import tomllib
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["name"], "trypulacion")
        self.assertEqual(project["scripts"], {"trypulacion": "agent_harness.cli:main",
                                              "agent-manager": "agent_harness.cli:main"})

    def test_the_skill_directory_and_frontmatter_carry_the_new_name(self):
        self.assertFalse((ROOT / "skills" / "agent-manager").exists())
        skill = ROOT / "skills" / "trypulacion"
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertIn("\nname: trypulacion\n", (skill / "SKILL.md").read_text())
        for name in ("trypulacion", "trypulacion-hook"):
            binary = skill / "bin" / name
            self.assertTrue(binary.is_file(), name)
            self.assertTrue(os.access(binary, os.X_OK), name)

    def test_the_launcher_names_the_new_python_override(self):
        launcher = (ROOT / "skills" / "trypulacion" / "bin" / "trypulacion").read_text()
        self.assertIn("TRYPULACION_PYTHON", launcher)
        self.assertIn('ROOT / "skills" / "trypulacion" / "bin" / "trypulacion"',
                      (ROOT / "skills" / "trypulacion" / "bin" / "trypulacion-hook").read_text())

    def test_readme_opens_with_the_new_name(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertTrue(readme.startswith("# trypulacion\n"))
        self.assertIn("~/.config/trypulacion", readme)
        self.assertIn("trypulacion doctor --sandbox", readme)


if __name__ == "__main__":
    unittest.main()
