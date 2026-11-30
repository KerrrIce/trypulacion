"""Hooks plan Task 5: the `install-hooks` / `uninstall-hooks` machinery.

Marker-scoped edits of the Claude Code and Codex user hook files: only
handlers whose command carries `trypulacion-hook-form=1` are ever added,
matched or removed; foreign handlers, groups, events and top-level keys keep
their bytes-in-meaning and their order. All selected files are prevalidated
before the first backup or write, so one invalid host file can never leave
the other modified. Every test uses a temporary home; no real user settings
are read or written.
"""
import contextlib
import io
import json
import os
import shlex
import stat
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import agent_harness
from agent_harness import cli
from agent_harness import hook_install
from agent_harness.hook_install import (
    CLAUDE_CONTEXT_MODE_GROUP,
    CODEX_CONTEXT_MODE_GROUP,
    CODEX_POSTCOMPACT_GROUP,
    HOOK_GROUPS,
    hook_groups,
    HOOK_SCRIPT,
    MARKER,
    hook_files,
    install_hooks,
    uninstall_hooks,
)
from tests.profile_fixtures import explicit_profile

#: The plan's exact command formula; the installer must reproduce it.
EXPECTED_COMMAND = ": trypulacion-hook-form=1; {} --host {} {}"

#: Review Focus 3 shapes: Orca's PreToolUse group and jcode's SessionStart
#: command, in the real settings.json structure (foreign, never touched).
ORCA_PRETOOLUSE_GROUP = {
    "matcher": "PreToolUse",
    "hooks": [{"type": "command",
               "command": ": orca-agent-hook-form=1; /Users/example/.orca/bin/orca-hook --host claude PreToolUse",
               "timeout": 15}],
}
JCODE_SESSIONSTART_GROUP = {
    "matcher": "startup|resume|clear",
    "hooks": [{"type": "command",
               "command": "/usr/local/bin/jcode hook --event SessionStart --host claude",
               "timeout": 10}],
}
FOREIGN_CLAUDE_SETTINGS = {
    "permissions": {"allow": ["Bash(git status)"]},
    "statusLine": {"type": "command", "command": "starship"},
    "hooks": {
        "SessionStart": [JCODE_SESSIONSTART_GROUP],
        "PreToolUse": [ORCA_PRETOOLUSE_GROUP],
    },
}
FOREIGN_CODEX_HOOKS = {
    "model": "gpt-5.2",
    "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": "/opt/devtool guard --event PreToolUse", "timeout": 20}]}]},
}


class HookInstallTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.files = hook_files(home=self.home)
        self.script = Path(self.tmp.name) / "checkout" / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("#!/usr/bin/python3\n")
        # The harness exports this while a job runs; the install tests need it gone.
        self.job = os.environ.pop("AGENT_MANAGER_JOB", None)

    def tearDown(self):
        if self.job is not None:
            os.environ["AGENT_MANAGER_JOB"] = self.job
        self.tmp.cleanup()

    def test_pi_and_jcode_hooks_preserve_foreign_configuration(self):
        files = hook_files(claude=False, codex=False, pi=True, jcode=True, home=self.home)
        jcode = self.home / ".jcode" / "config.toml"
        jcode.parent.mkdir(parents=True)
        jcode.write_text('[hooks]\npre_tool = ["existing-policy"]\nturn_end = "notify"\n')
        self.assertEqual([r["action"] for r in install_hooks(files, script=self.script)], ["installed", "installed"])
        with patch.object(hook_install, "HOOK_SCRIPT", self.script):
            report = hook_install.interactive_guard_report(home=self.home)
        self.assertEqual(report["pi"]["edit_guard"], "enforced")
        self.assertEqual(report["jcode"]["edit_guard"], "enforced")
        self.assertEqual([r["action"] for r in install_hooks(files, script=self.script)], ["already_installed", "already_installed"])
        self.assertIn('existing-policy', jcode.read_text())
        self.assertTrue(list(jcode.parent.glob('config.toml.bak-trypulacion-*')))
        self.assertEqual([r["action"] for r in uninstall_hooks(files, script=self.script)], ["removed", "removed"])
        self.assertIn('existing-policy', jcode.read_text())
        self.assertIn('turn_end = "notify"', jcode.read_text())

    def test_jcode_hooks_work_with_empty_config_and_table(self):
        path = self.home / ".jcode" / "config.toml"
        path.parent.mkdir(parents=True)
        for original in ("", "[hooks]", "[hooks]\nturn_end = 'notify'\n"):
            with self.subTest(original=original):
                path.write_text(original)
                files = [("jcode", path)]
                self.assertEqual(install_hooks(files, script=self.script)[0]["action"], "installed")
                self.assertEqual(install_hooks(files, script=self.script)[0]["action"], "already_installed")
                self.assertEqual(uninstall_hooks(files, script=self.script)[0]["action"], "removed")
                import tomllib
                self.assertNotIn("pre_tool", tomllib.loads(path.read_text()).get("hooks", {}))

    def test_jcode_multiline_foreign_hook_is_restored_exactly(self):
        path = self.home / ".jcode" / "config.toml"
        path.parent.mkdir(parents=True)
        original = '[hooks]\npre_tool = [\n  "policy-one", # retain\n  "policy-two",\n]\nturn_end = "notify"\n'
        path.write_text(original)
        install_hooks([("jcode", path)], script=self.script)
        uninstall_hooks([("jcode", path)], script=self.script)
        self.assertEqual(path.read_text(), original)

    def test_jcode_concurrent_edit_is_not_overwritten(self):
        path = self.home / ".jcode" / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text('[hooks]\nturn_end = "old"\n')
        fingerprint = hook_install._fingerprint
        def change_before_fingerprint(candidate):
            candidate.write_text('[hooks]\nturn_end = "new"\n')
            return fingerprint(candidate)
        with patch.object(hook_install, "_fingerprint", change_before_fingerprint):
            with self.assertRaises(ValueError):
                install_hooks([("jcode", path)], script=self.script)
        self.assertIn('turn_end = "new"', path.read_text())

    def test_pi_refuses_foreign_empty_extension(self):
        path = self.home / ".pi/agent/extensions/trypulacion.js"
        path.parent.mkdir(parents=True)
        path.write_text("")
        with self.assertRaises(ValueError):
            install_hooks([("pi", path)], script=self.script)
        self.assertEqual(path.read_text(), "")

    # -- helpers ---------------------------------------------------------

    def read_settings(self, path):
        return json.loads(Path(path).read_text())

    def marked_commands(self, path):
        data = self.read_settings(path)
        commands = []
        for groups in data.get("hooks", {}).values():
            for group in groups:
                for handler in group.get("hooks", []):
                    if MARKER in handler.get("command", ""):
                        commands.append((group.get("matcher"), handler["command"]))
        return commands

    def expected_command(self, script, host, event):
        return EXPECTED_COMMAND.format(shlex.quote(str(script)), host, event)


class InterfaceTests(HookInstallTestCase):
    def test_hook_files_follow_flags(self):
        self.assertEqual(hook_files(home=self.home),
                         [("claude", self.home / ".claude" / "settings.json"),
                          ("codex", self.home / ".codex" / "hooks.json")])
        self.assertEqual(hook_files(claude=False, home=self.home),
                         [("codex", self.home / ".codex" / "hooks.json")])
        self.assertEqual(hook_files(codex=False, home=self.home),
                         [("claude", self.home / ".claude" / "settings.json")])
        self.assertEqual(hook_files(claude=False, codex=False, home=self.home), [])

    def test_hook_script_is_the_bundled_checkout_script(self):
        expected = (Path(agent_harness.__file__).resolve().parents[1]
                    / "skills" / "trypulacion" / "bin" / "trypulacion-hook")
        self.assertEqual(HOOK_SCRIPT, expected)
        self.assertTrue(HOOK_SCRIPT.exists(), "the hook script must exist in this checkout")
        self.assertTrue(os.access(HOOK_SCRIPT, os.X_OK), "the hook script must stay executable")

    def test_group_spec_matches_the_plan(self):
        self.assertEqual(HOOK_GROUPS,
                         (("SessionStart", "startup|resume|clear|compact"),
                          ("PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|apply_patch"),
                          ("PreToolUse", "Bash"),
                          ("PostToolUse", "Bash"),
                          # Stage 5 Task 2b: the bounded prompt-capture hook.
                          # UserPromptSubmit is not a tool event; the empty
                          # matcher keeps the group shape both hosts parse.
                          ("UserPromptSubmit", "")))
        # Stage 5 Task 5 carry-over: the installed codex-cli 0.166.0 accepts
        # PostCompact in the hooks config (verified offline from its binary,
        # like every host fact), so Codex alone gains that group; Claude
        # Code names no such event.
        self.assertEqual(CODEX_POSTCOMPACT_GROUP, ("PostCompact", ""))
        # Stage 5 Task 6b: both hosts add one PreToolUse group covering
        # Context Mode's command-running tools (the shell guards must see
        # commands run outside the Bash matcher), placed after the Bash
        # groups; Codex still adds PostCompact on top.
        self.assertEqual(CLAUDE_CONTEXT_MODE_GROUP,
                         ("PreToolUse",
                          "mcp__plugin_context-mode_context-mode__ctx_execute"
                          "|mcp__plugin_context-mode_context-mode__ctx_batch"))
        self.assertEqual(CODEX_CONTEXT_MODE_GROUP,
                         ("PreToolUse",
                          "mcp__context-mode__ctx_execute|mcp__context-mode__ctx_batch"))
        self.assertEqual(hook_groups("codex"),
                         HOOK_GROUPS[:3] + (CODEX_CONTEXT_MODE_GROUP,)
                         + HOOK_GROUPS[3:] + (CODEX_POSTCOMPACT_GROUP,))
        self.assertEqual(hook_groups("claude"),
                         HOOK_GROUPS[:3] + (CLAUDE_CONTEXT_MODE_GROUP,) + HOOK_GROUPS[3:])


class InstallTests(HookInstallTestCase):
    def test_install_into_missing_files(self):
        results = install_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["installed", "installed"])
        self.assertEqual([r["host"] for r in results], ["claude", "codex"])
        self.assertEqual([r["file"] for r in results],
                         [str(self.home / ".claude" / "settings.json"),
                          str(self.home / ".codex" / "hooks.json")])
        for host, path in self.files:
            pairs = self.marked_commands(path)
            expected_count = 7 if host == "codex" else 6
            self.assertEqual(len(pairs), expected_count,
                             f"{host}: exactly its marked groups (both hosts add the "
                             "Context Mode matcher; codex adds PostCompact too)")
            expected = [(m, self.expected_command(self.script.resolve(), host, e))
                        for e, m in hook_groups(host)]
            self.assertEqual(sorted(pairs), sorted(expected))
            data = self.read_settings(path)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600,
                             f"{host}: a created settings file is mode 0600")
            # Handlers carry exactly the plan's shape.
            for groups in data["hooks"].values():
                for group in groups:
                    handler = group["hooks"][0]
                    if MARKER in handler.get("command", ""):
                        self.assertEqual(handler["type"], "command")
                        self.assertEqual(handler["timeout"], 5)

    def test_mode_kept_if_existing(self):
        settings = self.home / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"hooks": {}}')
        os.chmod(settings, 0o640)
        install_hooks([("claude", settings)], script=self.script)
        self.assertEqual(stat.S_IMODE(os.stat(settings).st_mode), 0o640)

    def test_idempotent(self):
        install_hooks(self.files, script=self.script)
        bytes_before = [(str(p), p.read_bytes()) for _, p in self.files]
        backups_before = sorted(str(p) for _, p in self.files for p in p.parent.glob("*.bak-trypulacion-*"))
        results = install_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["already_installed", "already_installed"])
        self.assertEqual([(str(p), p.read_bytes()) for _, p in self.files], bytes_before,
                         "an already-installed file is not rewritten at all")
        self.assertEqual(sorted(str(p) for _, p in self.files for p in p.parent.glob("*.bak-trypulacion-*")),
                         backups_before, "idempotent runs add no backup")

    def test_preserves_foreign_hooks(self):
        """Review Focus 3: Orca's and jcode's entries survive byte-for-byte in
        meaning and keep their leading position; other top-level keys stay."""
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS, indent=2))
        results = install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "installed")
        data = self.read_settings(claude)
        self.assertEqual(list(data), ["permissions", "statusLine", "hooks"],
                         "existing top-level keys keep their order and place")
        self.assertEqual(data["permissions"], FOREIGN_CLAUDE_SETTINGS["permissions"])
        self.assertEqual(data["statusLine"], FOREIGN_CLAUDE_SETTINGS["statusLine"])
        hooks = data["hooks"]
        self.assertEqual(list(hooks), ["SessionStart", "PreToolUse", "PostToolUse", "UserPromptSubmit"])
        self.assertEqual(hooks["SessionStart"][:1], [JCODE_SESSIONSTART_GROUP],
                         "the foreign group comes first and is unchanged")
        self.assertEqual(hooks["PreToolUse"][:1], [ORCA_PRETOOLUSE_GROUP])
        self.assertEqual(len(hooks["SessionStart"]), 2)
        self.assertEqual(len(hooks["PreToolUse"]), 4)  # foreign + edit + Bash + context-mode
        self.assertEqual(len(hooks["PostToolUse"]), 1)
        self.assertEqual(len(hooks["UserPromptSubmit"]), 1)

    def test_preserves_empty_foreign_groups_and_events(self):
        """Existing empty foreign groups/events are configuration too: install
        appends instead of normalizing them away."""
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        empty_group = {"matcher": "Foreign", "hooks": []}
        claude.write_text(json.dumps({"hooks": {"SessionStart": [], "PreToolUse": [empty_group],
                                                "PostToolUse": []}}))
        install_hooks([("claude", claude)], script=self.script)
        data = self.read_settings(claude)
        self.assertEqual(data["hooks"]["SessionStart"],
                         [{"matcher": "startup|resume|clear|compact",
                           "hooks": [{"type": "command",
                                      "command": self.expected_command(self.script.resolve(), "claude", "SessionStart"),
                                      "timeout": 5}]}])
        self.assertEqual(data["hooks"]["PreToolUse"][0], empty_group,
                         "the empty foreign group stays, unchanged and empty")
        self.assertEqual(len(data["hooks"]["PreToolUse"]), 4)
        self.assertEqual(len(data["hooks"]["PostToolUse"]), 1)
        self.assertEqual(len(data["hooks"]["UserPromptSubmit"]), 1)

    def test_refuses_unparseable_settings(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text("{")
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn(str(claude), str(ctx.exception))
        self.assertEqual(claude.read_text(), "{")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [], "no backup on refusal")

    def test_refuses_non_object_settings(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        original = '["not", "settings"]'
        claude.write_text(original)
        with self.assertRaises(ValueError):
            install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(claude.read_text(), original)

    def test_refuses_hooks_not_an_object(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        original = '{"hooks": []}'
        claude.write_text(original)
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn("hooks", str(ctx.exception))
        self.assertEqual(claude.read_text(), original)
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_other_checkout_refused(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        other = Path(self.tmp.name) / "other-checkout" / "trypulacion-hook"
        other.parent.mkdir(parents=True)
        other.write_text("#!/usr/bin/python3\n")
        marked = {"hooks": {"SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [
            {"type": "command",
             "command": self.expected_command(other.resolve(), "claude", "SessionStart"),
             "timeout": 5}]}]}}
        claude.write_text(json.dumps(marked))
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn(str(other.resolve()), str(ctx.exception), "the message names the other script path")
        self.assertIn("uninstall", str(ctx.exception))
        self.assertEqual(self.read_settings(claude), marked, "nothing changed")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_prevalidates_both_hosts_before_any_write(self):
        """One invalid host file must leave the other completely untouched."""
        claude = self.home / ".claude" / "settings.json"
        codex = self.home / ".codex" / "hooks.json"
        claude.parent.mkdir(parents=True)
        codex.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        codex.write_text("{")
        with self.assertRaises(ValueError):
            install_hooks(self.files, script=self.script)
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS,
                         "the valid file was not modified")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [],
                         "and not backed up either")
        self.assertEqual(codex.read_text(), "{")
        # The other direction: a foreign-checkout marker in codex must also
        # stop the claude write.
        codex.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command",
             "command": self.expected_command(Path("/other/checkout/trypulacion-hook"), "codex", "PreToolUse"),
             "timeout": 5}]}]}}))
        with self.assertRaises(ValueError):
            install_hooks(self.files, script=self.script)
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS)

    def test_dry_run_writes_nothing(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        before = claude.read_bytes()
        results = install_hooks(self.files, script=self.script, dry_run=True)
        self.assertEqual([r["action"] for r in results], ["would_install", "would_install"])
        self.assertEqual(claude.read_bytes(), before)
        self.assertFalse((self.home / ".codex" / "hooks.json").exists())
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_backup_written_once(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        install_hooks([("claude", claude)], script=self.script)
        backups = sorted(claude.parent.glob("settings.json.bak-trypulacion-*"))
        self.assertEqual(len(backups), 1, "exactly one backup per changed file")
        self.assertEqual(json.loads(backups[0].read_text()), FOREIGN_CLAUDE_SETTINGS,
                         "the backup holds the pre-install content")
        install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(sorted(claude.parent.glob("settings.json.bak-trypulacion-*")), backups,
                         "the idempotent second install adds no second backup")

    def test_missing_file_install_makes_no_backup(self):
        results = install_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["installed", "installed"])
        for _, path in self.files:
            self.assertEqual(list(path.parent.glob("*.bak-trypulacion-*")), [],
                             "creating a missing file needs no backup")

    def test_backup_not_overwritten_on_timestamp_collision(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        stamp = "20260101-000000"
        collision = claude.parent / f"settings.json.bak-trypulacion-{stamp}"
        collision.write_text("sentinel-from-an-earlier-backup")
        real_datetime = hook_install.datetime

        class FixedDatetime:
            @staticmethod
            def now():
                return real_datetime(2026, 1, 1, 0, 0, 0)

        with patch("agent_harness.hook_install.datetime", FixedDatetime):
            install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(collision.read_text(), "sentinel-from-an-earlier-backup",
                         "an existing backup is never overwritten")
        second = claude.parent / f"settings.json.bak-trypulacion-{stamp}-2"
        self.assertEqual(sorted(p.name for p in claude.parent.glob("settings.json.bak-trypulacion-*")),
                         sorted([collision.name, second.name]))
        self.assertEqual(json.loads(second.read_text()), FOREIGN_CLAUDE_SETTINGS)

    def test_script_path_with_space_is_quoted(self):
        spaced = Path(self.tmp.name) / "My Checkout" / "trypulacion-hook"
        spaced.parent.mkdir(parents=True)
        spaced.write_text("#!/usr/bin/python3\n")
        claude = self.home / ".claude" / "settings.json"
        install_hooks([("claude", claude)], script=spaced)
        pairs = self.marked_commands(claude)
        expected = self.expected_command(spaced.resolve(), "claude", "SessionStart")
        self.assertIn(("startup|resume|clear|compact", expected), pairs)
        # The command must survive a real shell split with the space intact.
        tokens = shlex.split(expected)
        self.assertEqual(tokens[2], str(spaced.resolve()))
        # And a second install from the same path recognizes it (already_installed).
        results = install_hooks([("claude", claude)], script=spaced)
        self.assertEqual(results[0]["action"], "already_installed")

    def test_job_environment_refuses(self):
        os.environ["AGENT_MANAGER_JOB"] = "abc123"
        try:
            for dry_run in (False, True):
                with self.assertRaises(ValueError):
                    install_hooks(self.files, script=self.script, dry_run=dry_run)
                with self.assertRaises(ValueError):
                    uninstall_hooks(self.files, script=self.script, dry_run=dry_run)
        finally:
            os.environ.pop("AGENT_MANAGER_JOB")
        for _, path in self.files:
            self.assertFalse(path.exists())


class UninstallTests(HookInstallTestCase):
    def test_uninstall_removes_only_ours(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        install_hooks([("claude", claude)], script=self.script)
        results = uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "removed")
        data = self.read_settings(claude)
        self.assertEqual(data["permissions"], FOREIGN_CLAUDE_SETTINGS["permissions"])
        self.assertEqual(data["statusLine"], FOREIGN_CLAUDE_SETTINGS["statusLine"])
        hooks = data["hooks"]
        self.assertEqual(hooks["SessionStart"], [JCODE_SESSIONSTART_GROUP], "foreign groups stay")
        self.assertEqual(hooks["PreToolUse"], [ORCA_PRETOOLUSE_GROUP])
        self.assertNotIn("PostToolUse", hooks, "an event left empty by our removal is removed")
        self.assertNotIn("UserPromptSubmit", hooks, "the prompt-capture group is removed too")
        self.assertEqual(self.marked_commands(claude), [])

    def test_uninstall_roundtrip_restores_foreign_settings(self):
        codex = self.home / ".codex" / "hooks.json"
        codex.parent.mkdir(parents=True)
        codex.write_text(json.dumps(FOREIGN_CODEX_HOOKS))
        install_hooks([("codex", codex)], script=self.script)
        self.assertNotEqual(self.read_settings(codex), FOREIGN_CODEX_HOOKS)
        uninstall_hooks([("codex", codex)], script=self.script)
        self.assertEqual(self.read_settings(codex), FOREIGN_CODEX_HOOKS,
                         "install + uninstall leaves the foreign document equal")

    def test_uninstall_keeps_foreign_groups_emptied_by_nothing(self):
        """An empty foreign group/event is configuration: uninstall must not
        drop it just because it is empty."""
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        empty_group = {"matcher": "Foreign", "hooks": []}
        claude.write_text(json.dumps({"hooks": {"PreToolUse": [empty_group], "Stop": []}}))
        install_hooks([("claude", claude)], script=self.script)
        uninstall_hooks([("claude", claude)], script=self.script)
        data = self.read_settings(claude)
        self.assertEqual(data["hooks"]["PreToolUse"], [empty_group])
        self.assertEqual(data["hooks"]["Stop"], [])

    def test_uninstall_missing_files_reports_not_installed(self):
        results = uninstall_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["not_installed", "not_installed"])
        for _, path in self.files:
            self.assertFalse(path.exists())

    def test_uninstall_without_marked_handlers_reports_not_installed(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        results = uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "not_installed")
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS)
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_uninstall_refuses_unparseable_settings(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text("{")
        with self.assertRaises(ValueError):
            uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(claude.read_text(), "{")

    def test_uninstall_dry_run_writes_nothing(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        install_hooks([("claude", claude)], script=self.script)
        before = claude.read_bytes()
        results = uninstall_hooks([("claude", claude)], script=self.script, dry_run=True)
        self.assertEqual(results[0]["action"], "would_remove")
        self.assertEqual(claude.read_bytes(), before)
        self.assertEqual(len(list(claude.parent.glob("*.bak-trypulacion-*"))), 1,
                         "only the install backup exists; the dry run added none")


class Issue033CorrectionTests(HookInstallTestCase):
    """The bounded correction for the four primary-probed defects: null
    `hooks` refusal, symmetric uninstall prevalidation (foreign checkout),
    prefix-based ownership, and settings-file symlink preservation."""

    # 1. hooks:null is an existing non-object hooks value: refuse.

    def test_install_refuses_null_hooks(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        original = '{"hooks": null}'
        claude.write_text(original)
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn("hooks", str(ctx.exception))
        self.assertEqual(claude.read_text(), original)
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_uninstall_refuses_null_hooks(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        original = '{"hooks": null, "other": 1}'
        claude.write_text(original)
        with self.assertRaises(ValueError):
            uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(claude.read_text(), original)

    def test_null_hooks_in_one_host_stops_the_other_hosts_write(self):
        claude = self.home / ".claude" / "settings.json"
        codex = self.home / ".codex" / "hooks.json"
        claude.parent.mkdir(parents=True)
        codex.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        codex.write_text('{"hooks": null}')
        with self.assertRaises(ValueError):
            install_hooks(self.files, script=self.script)
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS)
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])
        self.assertEqual(codex.read_text(), '{"hooks": null}')

    # 2. uninstall prevalidates foreign checkouts exactly like install.

    def test_uninstall_refuses_other_checkout_in_single_file(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        other = Path(self.tmp.name) / "other-checkout" / "trypulacion-hook"
        other.parent.mkdir(parents=True)
        other.write_text("#!/usr/bin/python3\n")
        # A mixed file: one prefix-owned handler of this checkout plus one of
        # another checkout. Uninstall must refuse, not partially edit.
        mixed = {"hooks": {
            "SessionStart": [
                {"matcher": "startup|resume|clear|compact", "hooks": [
                    {"type": "command",
                     "command": self.expected_command(self.script.resolve(), "claude", "SessionStart"),
                     "timeout": 5}]},
                {"matcher": "startup|resume|clear|compact", "hooks": [
                    {"type": "command",
                     "command": self.expected_command(other.resolve(), "claude", "SessionStart"),
                     "timeout": 5}]},
            ]}}
        claude.write_text(json.dumps(mixed))
        with self.assertRaises(ValueError) as ctx:
            uninstall_hooks([("claude", claude)], script=self.script)
        self.assertIn(str(other.resolve()), str(ctx.exception))
        self.assertIn("uninstall", str(ctx.exception))
        self.assertEqual(self.read_settings(claude), mixed, "nothing changed")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_uninstall_other_checkout_in_one_host_stops_the_other(self):
        claude = self.home / ".claude" / "settings.json"
        codex = self.home / ".codex" / "hooks.json"
        claude.parent.mkdir(parents=True)
        codex.parent.mkdir(parents=True)
        install_hooks([("claude", claude)], script=self.script)
        claude_after_install = claude.read_bytes()
        other = Path("/other/checkout/trypulacion-hook")
        codex.write_text(json.dumps({"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command",
             "command": self.expected_command(other, "codex", "PostToolUse"),
             "timeout": 5}]}]}}))
        with self.assertRaises(ValueError):
            uninstall_hooks(self.files, script=self.script)
        self.assertEqual(claude.read_bytes(), claude_after_install,
                         "the untouched host was not modified or uninstalled")
        self.assertIn(MARKER, claude.read_text(), "our handlers stay in place")

    # 3. Ownership is the reserved command prefix, not a substring mention.

    def foreign_mention_command(self, script, host, event):
        return ("echo maintenance: trypulacion-hook-form=1; "
                + str(script) + " --host " + host + " " + event)

    def test_non_prefix_marker_mention_is_foreign_on_uninstall(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        mention = self.foreign_mention_command(self.script.resolve(), "claude", "SessionStart")
        document = {"hooks": {"SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [
            {"type": "command", "command": mention, "timeout": 5}]}]}}
        claude.write_text(json.dumps(document, indent=2))
        before = claude.read_bytes()
        results = uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "not_installed",
                         "a command that merely mentions the marker is not ours")
        self.assertEqual(claude.read_bytes(), before, "exact byte preservation")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_non_prefix_mention_survives_install_uninstall_roundtrip(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        mention = self.foreign_mention_command(Path("/elsewhere/trypulacion-hook"), "claude", "SessionStart")
        document = {"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
            {"type": "command", "command": mention, "timeout": 5}]}]}}
        claude.write_text(json.dumps(document))
        install_hooks([("claude", claude)], script=self.script)
        data = self.read_settings(claude)
        self.assertEqual(data["hooks"]["SessionStart"][0]["hooks"][0]["command"], mention,
                         "the non-prefix mention is untouched by install")
        uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(self.read_settings(claude), document,
                         "roundtrip restores the document with the mention intact")

    def test_non_prefix_mention_of_other_checkout_is_not_a_refusal(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        mention = self.foreign_mention_command(Path("/other/checkout/trypulacion-hook"), "claude", "SessionStart")
        document = {"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
            {"type": "command", "command": mention, "timeout": 5}]}]}}
        claude.write_text(json.dumps(document))
        results = install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(results[0]["action"], "installed",
                         "an embedded mention is text, not a cross-checkout install")
        data = self.read_settings(claude)
        self.assertEqual(data["hooks"]["SessionStart"][0]["hooks"][0]["command"], mention)

    # 4. Settings-file symlinks are refused, links and targets preserved.

    def test_install_refuses_settings_file_symlink(self):
        self.home.mkdir()
        target = self.home / "real-settings.json"
        target.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.symlink_to(target)
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn("symlink", str(ctx.exception))
        self.assertTrue(claude.is_symlink(), "the link itself is preserved")
        self.assertEqual(self.read_settings(target), FOREIGN_CLAUDE_SETTINGS,
                         "the target is unchanged")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])
        with self.assertRaises(ValueError):
            uninstall_hooks([("claude", claude)], script=self.script)
        self.assertTrue(claude.is_symlink())

    def test_refuses_dangling_settings_symlink(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.symlink_to(self.home / "gone.json")
        with self.assertRaises(ValueError):
            install_hooks([("claude", claude)], script=self.script)
        self.assertTrue(claude.is_symlink(), "even a dangling link is preserved")
        self.assertFalse(claude.exists(), "and its missing target is not created")
        self.assertFalse((self.home / "gone.json").exists())

    def test_symlink_in_one_host_stops_the_other_hosts_write(self):
        claude = self.home / ".claude" / "settings.json"
        codex = self.home / ".codex" / "hooks.json"
        claude.parent.mkdir(parents=True)
        codex.parent.mkdir(parents=True)
        target = self.home / "real-settings.json"
        target.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        claude.symlink_to(target)
        codex.write_text(json.dumps(FOREIGN_CODEX_HOOKS))
        with self.assertRaises(ValueError):
            install_hooks(self.files, script=self.script)
        self.assertEqual(self.read_settings(codex), FOREIGN_CODEX_HOOKS,
                         "the other host's file was not modified")
        self.assertEqual(list(codex.parent.glob("*.bak-trypulacion-*")), [])
        self.assertTrue(claude.is_symlink())

    def test_symlinked_parent_directory_is_allowed(self):
        real_claude = self.home / "real-claude"
        real_claude.mkdir(parents=True)
        linked = self.home / "linked-home"
        linked.mkdir()
        (linked / ".claude").symlink_to(real_claude, target_is_directory=True)
        results = install_hooks(hook_files(claude=True, codex=False, home=linked), script=self.script)
        self.assertEqual(results[0]["action"], "installed")
        settings = real_claude / "settings.json"
        self.assertTrue(settings.exists(), "the file lands in the real directory")
        self.assertEqual(len(self.marked_commands(settings)), 6)


class InstallerHardeningTests(HookInstallTestCase):
    """Q5b (docs/plans/specs/q5b-installer.md): the three deferred installer
    observations — hardlinked settings files, the stale-plan race between
    the preflight read and the write, and the per-file atomic write (temp
    file + os.replace; a multi-file transaction is deliberately not built,
    backups cover that case)."""

    # 1. A settings file with more than one hard link is refused before any
    #    write, exactly like a settings-file symlink.

    def test_install_refuses_hardlinked_settings(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        alias = self.home / "settings-alias.json"
        os.link(claude, alias)
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn("hard link", str(ctx.exception))
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS,
                         "nothing changed")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])
        self.assertEqual(self.read_settings(alias), FOREIGN_CLAUDE_SETTINGS,
                         "the other name still sees the same untouched file")
        with self.assertRaises(ValueError):
            uninstall_hooks([("claude", claude)], script=self.script)
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS)

    def test_hardlinked_file_in_one_host_stops_the_other_hosts_write(self):
        claude = self.home / ".claude" / "settings.json"
        codex = self.home / ".codex" / "hooks.json"
        for parent in (claude.parent, codex.parent):
            parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        codex.write_text(json.dumps(FOREIGN_CODEX_HOOKS))
        os.link(codex, self.home / "codex-alias.json")
        with self.assertRaises(ValueError):
            install_hooks(self.files, script=self.script)
        self.assertEqual(self.read_settings(claude), FOREIGN_CLAUDE_SETTINGS,
                         "the valid host's file was not modified")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])
        self.assertEqual(self.read_settings(codex), FOREIGN_CODEX_HOOKS)

    # 2. A settings file that changed between the preflight read and the
    #    write is refused (detect-and-refuse), never overwritten: the
    #    concurrent edit wins.

    def test_install_refuses_settings_changed_after_preflight(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        concurrent = {"hooks": {}, "note": "edited while the installer ran"}
        real_apply = hook_install._apply_missing

        def apply_missing_and_simulate_the_concurrent_edit(settings, script, host, missing):
            # The external edit lands after the preflight read, before our write.
            claude.write_text(json.dumps(concurrent))
            return real_apply(settings, script, host, missing)

        with patch("agent_harness.hook_install._apply_missing",
                   side_effect=apply_missing_and_simulate_the_concurrent_edit):
            with self.assertRaises(ValueError) as ctx:
                install_hooks([("claude", claude)], script=self.script)
        self.assertIn("changed since", str(ctx.exception))
        self.assertEqual(self.read_settings(claude), concurrent,
                         "the concurrent edit wins; our hooks were not written")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [],
                         "nothing was backed up or written")

    def test_uninstall_refuses_settings_changed_after_preflight(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        install_hooks([("claude", claude)], script=self.script)
        concurrent = {"hooks": {"SessionStart": []},
                      "note": "edited while the uninstaller ran"}
        real_remove = hook_install._remove_marked

        def remove_marked_and_simulate_the_concurrent_edit(settings, script):
            claude.write_text(json.dumps(concurrent))
            return real_remove(settings, script)

        with patch("agent_harness.hook_install._remove_marked",
                   side_effect=remove_marked_and_simulate_the_concurrent_edit):
            with self.assertRaises(ValueError) as ctx:
                uninstall_hooks([("claude", claude)], script=self.script)
        self.assertIn("changed since", str(ctx.exception))
        self.assertEqual(self.read_settings(claude), concurrent,
                         "the concurrent edit wins; our handlers were not removed")

    def test_file_appearing_after_preflight_is_refused(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        concurrent = json.dumps({"hooks": {}, "note": "created while the installer ran"})
        real_apply = hook_install._apply_missing

        def apply_missing_and_create_the_file(settings, script, host, missing):
            claude.write_text(concurrent)
            return real_apply(settings, script, host, missing)

        with patch("agent_harness.hook_install._apply_missing",
                   side_effect=apply_missing_and_create_the_file):
            with self.assertRaises(ValueError):
                install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(claude.read_text(), concurrent,
                         "an unvalidated file that appeared mid-run is never replaced")

    # 3. A write that fails partway leaves the settings file fully old: the
    #    write goes to a temp file in the same directory and lands with
    #    os.replace. (Pinned as-is; no multi-file transaction.)

    def test_failed_write_leaves_the_file_fully_old(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        before = claude.read_bytes()

        def dump_that_fails_partway(obj, handle, **kwargs):
            handle.write('{"hooks": {')  # partial garbage, then the disk "fails"
            raise OSError("simulated disk full")

        with patch.object(hook_install.json, "dump", dump_that_fails_partway):
            with self.assertRaises(OSError):
                install_hooks([("claude", claude)], script=self.script)
        self.assertEqual(claude.read_bytes(), before, "the settings file is fully old")
        self.assertEqual([p.name for p in claude.parent.iterdir()
                          if p.name.endswith(".tmp")], [],
                         "the failed temporary write leaves no stray temp file")


class Q5bCorrectionTests(HookInstallTestCase):
    """The 2026-11-06 review correction round: the preflight fingerprint
    must be the digest of the exact bytes `_load` parsed (no second read at
    preflight), and a path that cannot be read at the just-before-write
    re-check is refused as changed, never an escaping OSError."""

    def test_edit_landing_between_the_preflight_read_and_the_fingerprint_is_refused(self):
        # The preflight used to read the file twice (the parse, then a
        # separate fingerprint read); an external edit landing between the
        # two made the stale check compare against bytes the plan was not
        # built from, and the stale plan still overwrote the edit.
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        concurrent = json.dumps(
            {"hooks": {}, "note": "edited between the parse and the fingerprint"})
        real_load = hook_install._load

        def load_and_simulate_the_concurrent_edit(path):
            result = real_load(path)
            Path(path).write_text(concurrent)  # lands after the parse, before any fingerprint
            return result

        with patch("agent_harness.hook_install._load",
                   side_effect=load_and_simulate_the_concurrent_edit):
            with self.assertRaises(ValueError) as ctx:
                install_hooks([("claude", claude)], script=self.script)
        self.assertIn("changed since", str(ctx.exception))
        self.assertEqual(claude.read_text(), concurrent,
                         "the concurrent edit wins; the stale plan is not written")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_path_becoming_a_directory_after_preflight_is_refused(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        real_apply = hook_install._apply_missing

        def apply_missing_and_replace_the_file_with_a_directory(settings, script, host, missing):
            claude.unlink()
            claude.mkdir()
            return real_apply(settings, script, host, missing)

        with patch("agent_harness.hook_install._apply_missing",
                   side_effect=apply_missing_and_replace_the_file_with_a_directory):
            with self.assertRaises(ValueError) as ctx:
                install_hooks([("claude", claude)], script=self.script)
        self.assertIn("changed since", str(ctx.exception))
        self.assertTrue(claude.is_dir(), "the replacement directory is left alone")
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_file_becoming_unreadable_after_preflight_is_refused(self):
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(json.dumps(FOREIGN_CLAUDE_SETTINGS))
        real_apply = hook_install._apply_missing

        def apply_missing_and_drop_read_permission(settings, script, host, missing):
            os.chmod(claude, 0)
            return real_apply(settings, script, host, missing)

        with patch("agent_harness.hook_install._apply_missing",
                   side_effect=apply_missing_and_drop_read_permission):
            with self.assertRaises(ValueError) as ctx:
                install_hooks([("claude", claude)], script=self.script)
        self.assertIn("changed since", str(ctx.exception),
                      "an unreadable file reads as changed, not as an OSError")


class HookCLITests(unittest.TestCase):
    """`install-hooks` / `uninstall-hooks` through cli.main.

    The global --home is the manager PROFILE; the target user home comes
    from the environment, so every invocation runs with a scratch HOME.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.user_home = self.root / "user-home"
        self.user_home.mkdir()
        self.profile = self.root / "profile"
        self.profile.mkdir()
        # The profile names its manager and worker: `doctor` resolves the
        # roles, and a bare {"profile": "manager"} would look for a CLI on
        # PATH, absent on a clean runner. The role executables are the
        # harmless /usr/bin/true for the same reason: doctor requires them.
        (self.profile / "config.json").write_text(json.dumps(explicit_profile(
            codex_bin="/usr/bin/true", claude_bin="/usr/bin/true", pi_bin="/usr/bin/true")))
        self.job = os.environ.pop("AGENT_MANAGER_JOB", None)

    def tearDown(self):
        if self.job is not None:
            os.environ["AGENT_MANAGER_JOB"] = self.job
        self.temp.cleanup()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"HOME": str(self.user_home)}):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(self.profile), *args])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def json_part(out):
        """The JSON document in a command's output, without the trust note."""
        note = "Codex runs new hooks only after you trust them: open Codex and run /hooks."
        text = out.strip()
        if text.endswith(note):
            text = text[:text.rindex(note)].strip()
        return json.loads(text)

    def test_cli_selects_pi_and_jcode_without_default_hosts(self):
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            code, out, err = self.run_cli("install-hooks", "--pi", "--jcode", "--dry-run")
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0, err)
        self.assertEqual([r["host"] for r in self.json_part(out)], ["pi", "jcode"])

    def test_cli_skill_targets_only_selected_hosts(self):
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            code, out, err = self.run_cli("install-skill", "--pi", "--jcode", "--scope", "global")
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0, err)
        self.assertEqual([item["action"] for item in json.loads(out)], ["linked", "linked"])
        self.assertTrue((self.user_home / ".pi/agent/skills/trypulacion").is_symlink())
        self.assertTrue((self.user_home / ".jcode/skills/trypulacion").is_symlink())
        self.assertFalse((self.user_home / ".claude").exists())
        self.assertFalse((self.user_home / ".agents").exists())

    def test_doctor_reports_interactive_host_tiers_and_guard_state(self):
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            code, out, err = self.run_cli("doctor")
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0, err)
        hosts = json.loads(out)["interactive_hosts"]
        self.assertEqual(hosts["pi"], {"tier": "tested", "edit_guard": "instruction only"})
        self.assertEqual(hosts["jcode"], {"tier": "tested", "edit_guard": "instruction only"})
        self.assertEqual(hosts["claude"]["tier"], "tested")
        self.assertEqual(hosts["codex"]["tier"], "tested")

    def test_interactive_tiers_follow_manager_compatibility(self):
        from agent_harness.compat import COMPATIBILITY
        from agent_harness.host_context import CODEX_VERIFIED_VERSION
        hosts = hook_install.interactive_guard_report(home=self.user_home)
        self.assertEqual(set(hosts), {"claude", "codex", "pi", "jcode"})
        for host, report in hosts.items():
            with self.subTest(host=host):
                self.assertEqual(report["tier"], COMPATIBILITY[(host, "manager")][0])
        self.assertEqual(COMPATIBILITY[("codex", "manager")], ("tested", ("0.166.0",)))
        self.assertEqual(CODEX_VERIFIED_VERSION, "0.166.0")

    def test_cli_dry_run_targets_scratch_home_and_creates_no_runtime(self):
        code, out, err = self.run_cli("install-hooks", "--dry-run")
        self.assertEqual(code, 0, err)
        results = self.json_part(out)
        self.assertEqual(results, [{"file": str(self.user_home / ".claude" / "settings.json"),
                                    "host": "claude", "action": "would_install"},
                                   {"file": str(self.user_home / ".codex" / "hooks.json"),
                                    "host": "codex", "action": "would_install"}])
        self.assertTrue(out.strip().endswith(
            "Codex runs new hooks only after you trust them: open Codex and run /hooks."),
            "install-hooks output ends with the Codex trust note")
        self.assertFalse((self.user_home / ".claude").exists())
        self.assertFalse((self.user_home / ".codex").exists())
        self.assertFalse((self.profile / ".runtime").exists(),
                         "hook commands must not construct the runtime or Store")

    def test_cli_install_then_uninstall_in_scratch_home(self):
        code, out, err = self.run_cli("install-hooks")
        self.assertEqual(code, 0, err)
        self.assertEqual([r["action"] for r in self.json_part(out)],
                         ["installed", "installed"])
        for relative in (".claude/settings.json", ".codex/hooks.json"):
            path = self.user_home / relative
            self.assertTrue(path.exists(), relative)
            self.assertIn(MARKER, path.read_text())
        self.assertFalse((self.profile / ".runtime").exists(),
                         "a real install is routed before Store construction too")
        code, out, err = self.run_cli("uninstall-hooks")
        self.assertEqual(code, 0, err)
        self.assertEqual([r["action"] for r in json.loads(out)], ["removed", "removed"])
        for relative in (".claude/settings.json", ".codex/hooks.json"):
            self.assertNotIn(MARKER, (self.user_home / relative).read_text())
        code, out, err = self.run_cli("uninstall-hooks")
        self.assertEqual([r["action"] for r in json.loads(out)], ["not_installed", "not_installed"])

    def test_cli_uninstall_has_no_trust_note(self):
        self.run_cli("install-hooks")
        code, out, err = self.run_cli("uninstall-hooks")
        self.assertEqual(code, 0, err)
        self.assertNotIn("trust", out)

    def test_cli_single_host_flag(self):
        code, out, err = self.run_cli("install-hooks", "--claude", "--dry-run")
        self.assertEqual(code, 0, err)
        results = self.json_part(out)
        self.assertEqual([r["host"] for r in results], ["claude"])
        code, out, err = self.run_cli("install-hooks", "--codex", "--dry-run")
        self.assertEqual([r["host"] for r in self.json_part(out)], ["codex"])

    def test_cli_refusal_creates_no_runtime_and_no_files(self):
        claude = self.user_home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text("{")
        code, out, err = self.run_cli("install-hooks")
        self.assertEqual(code, 1)
        self.assertIn("error:", err)
        self.assertIn(str(claude), err)
        self.assertEqual(claude.read_text(), "{")
        self.assertFalse((self.user_home / ".codex").exists())
        self.assertFalse((self.profile / ".runtime").exists())

    def test_cli_job_environment_refuses(self):
        os.environ["AGENT_MANAGER_JOB"] = "abc123"
        try:
            code, out, err = self.run_cli("install-hooks")
        finally:
            os.environ.pop("AGENT_MANAGER_JOB")
        self.assertEqual(code, 1)
        self.assertIn("inside a job", err)
        self.assertFalse((self.user_home / ".claude").exists())
        self.assertFalse((self.profile / ".runtime").exists())


class Q5cCarryOverTests(HookInstallTestCase):
    """The Q5b review carry-over, fixed in Q5c: `_load` decodes UTF-8
    explicitly (never the BOM auto-detection `json.loads` applies to raw
    bytes) and refuses a settings path that is a directory with the real
    cause instead of the hardlink message a directory's link count produces."""

    def test_utf16_settings_are_refused_like_invalid_json(self):
        # json.loads(bytes) silently auto-detects a UTF-16/32 BOM; the
        # installer parses UTF-8 text only, so a decode error is the same
        # refusal as invalid JSON and nothing changes anywhere.
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        original = json.dumps({"hooks": {}}, indent=2).encode("utf-16")
        claude.write_bytes(original)
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn("not valid JSON", str(ctx.exception))
        self.assertEqual(claude.read_bytes(), original)
        self.assertEqual(list(claude.parent.glob("*.bak-trypulacion-*")), [])

    def test_directory_settings_path_is_refused_as_a_directory(self):
        # A directory has st_nlink >= 2, so the hardlink check used to fire
        # first with a misleading message; the refusal must name the cause.
        claude = self.home / ".claude" / "settings.json"
        claude.mkdir(parents=True)
        with self.assertRaises(ValueError) as ctx:
            install_hooks([("claude", claude)], script=self.script)
        self.assertIn("is a directory", str(ctx.exception))
        self.assertNotIn("hard link", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
