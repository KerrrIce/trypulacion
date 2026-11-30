"""Stage 5 Task 1a: offline manager profile resolution (read-only inventory).

`agent_harness.manager_profile.resolve_profile` inventories, per host and
mode, exactly what a manager session would get: CLI version, integrations,
instruction sources, MCP launch metadata (references and hashes only, never
environment values), permission roots from the existing Boundary, hooks, and
the launch surface the harness's current manager command actually produces.
`compare_profiles` names the exact capability that differs between the
interactive and headless profiles of one host.

Every test runs against temporary host configurations (CODEX_HOME /
CLAUDE_CONFIG_DIR / HOME all point into a temp tree) and fake executables on
a temp PATH whose only behavior is to log their argv and print a version:
the real ~/.codex, ~/.claude and ~/.config are never read here.
"""
import copy
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_harness.config import Config
from agent_harness import hook_install, manager_profile

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "manager_profile"

# The fake tool versions the temp PATH prints; resolve() records them.
FAKE_VERSIONS = {
    "codex": "codex-cli 0.166.0",
    "claude": "2.1.5 (Claude Code)",
    "rtk": "rtk 1.4.2",
    "ocr": "open-code-review 0.9.3",
    "context-mode": "context-mode 0.3.0",
    "basic-memory": "basic-memory 1.2.7",
}
ALL_TOOLS = tuple(sorted(FAKE_VERSIONS))
INTEGRATION_IDS = {"basic_memory", "context_mode", "ocr", "pi", "pi_memory",
                   "ponytail", "rtk", "superpowers"}
# Every argv the resolver may ever run: version probes and help-flag checks
# only (spec: probes that cannot spend model tokens).
WHITELISTED_PROBES = {
    ("codex", "--version"), ("claude", "--version"), ("rtk", "--version"),
    ("ocr", "--version"), ("context-mode", "--version"), ("basic-memory", "--version"),
    ("ocr", "review", "--help"),
}


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ProfileTestCase(unittest.TestCase):
    """A temp world: host configs, integration sources, a git-repo folder and
    fake executables that log every invocation."""

    def setUp(self):
        # Task 3c: profile resolution health-probes claude-mem; the pinned
        # closed port keeps every resolve hermetic (never the real worker
        # that may run on the host).
        from tests.test_claude_mem import pin_closed_port
        pin_closed_port(self)
        self.temp = tempfile.TemporaryDirectory(prefix="manager-profile-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "hostbin"
        self.bin.mkdir()
        self.probe_log = self.root / "probes.log"
        self.codex_home = self.root / "codex-home"
        self.claude_dir = self.root / "claude-home"
        self.scratch = self.root / "scratch"
        self.sources = self.root / "sources"
        for path in (self.codex_home, self.claude_dir, self.scratch):
            path.mkdir()

        # -- host configurations (fixture copies, never the real home) ------
        (self.codex_home / "config.toml").write_bytes((FIXTURES / "codex_config.toml").read_bytes())
        (self.codex_home / "hooks.json").write_bytes((FIXTURES / "codex_hooks.json").read_bytes())
        (self.codex_home / "AGENTS.md").write_text("User codex instructions.\n")
        (self.claude_dir / "settings.json").write_bytes((FIXTURES / "claude_settings.json").read_bytes())
        (self.claude_dir / ".claude.json").write_bytes((FIXTURES / "claude_mcp.json").read_bytes())
        (self.claude_dir / "CLAUDE.md").write_text("User claude instructions.\n")

        # -- integration sources -------------------------------------------
        for skill in ("brainstorming", "writing-plans"):
            path = self.sources / "superpowers" / "skills" / skill
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(f"---\nname: {skill}\ndescription: fake\n---\nbody\n")
        for skill in ("ponytail", "ponytail-review"):
            path = self.sources / "ponytail" / "skills" / skill
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(f"---\nname: {skill}\ndescription: fake\n---\nbody\n")
        path = self.sources / "ecc" / "skills" / "python-patterns"
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text("---\nname: python-patterns\ndescription: fake\n---\nbody\n")
        self.pi_memory = self.sources / "pi-memory"
        self.pi_memory.mkdir()
        (self.pi_memory / "memory.db").write_text("{}\n")

        # -- the project folder: a real git repository ----------------------
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", str(self.repo))
        self.git("-C", str(self.repo), "config", "user.email", "t@example.com")
        self.git("-C", str(self.repo), "config", "user.name", "T")
        (self.repo / "AGENTS.md").write_text("Project codex instructions.\n")
        (self.repo / "CLAUDE.md").write_text("Project claude instructions.\n")
        # Basic Memory's shared notes root for this project (decision 7).
        self.notes = self.sources / "basic_memory" / "repo"
        self.notes.mkdir(parents=True)
        (self.notes / "note.md").write_text("note\n")
        self.make_bins()
        self.make_pi_layouts()

    def make_pi_layouts(self):
        """Task-owned fake Pi installs (s5-pi-managed-install): an npm-global
        layout on the fixture PATH and a self-managed layout the pi tests point
        pi_bin at — never the real ~/.pi."""
        self.npm_pi_root = self.root / "piroot"
        package = self.npm_pi_root / "lib" / "node_modules" / "@earendil-works" / "pi-coding-agent"
        entry = package / "dist" / "bundle" / "cli.js"
        entry.parent.mkdir(parents=True)
        entry.write_text("#!/usr/bin/env node\n")
        entry.chmod(0o755)
        (package / "package.json").write_text(json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "version": "1.4.0-fixture"}))
        (self.npm_pi_root / "bin").mkdir(parents=True)
        pi = self.npm_pi_root / "bin" / "pi"
        pi.symlink_to(os.path.relpath(entry, pi.parent))

        agent = self.root / "managed-agent"
        release = agent / "install" / "releases" / "9.8.7"
        release_package = release / "node_modules" / "@earendil-works" / "pi-coding-agent"
        release_entry = release_package / "dist" / "bundle" / "cli.js"
        release_entry.parent.mkdir(parents=True)
        release_entry.write_text("#!/usr/bin/env node\n")
        release_entry.chmod(0o755)
        (release_package / "package.json").write_text(json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "version": "9.8.7"}))
        dotbin = release / "node_modules" / ".bin" / "pi"
        dotbin.parent.mkdir(parents=True)
        dotbin.symlink_to(os.path.relpath(release_entry, dotbin.parent))
        (agent / "bin").mkdir(parents=True)
        launcher = agent / "bin" / "pi"
        launcher.write_text("#!/bin/sh\nexec nothing\n")
        launcher.chmod(0o755)
        (agent / "install" / "current-version").write_text("9.8.7\n")
        self.managed_launcher = launcher

    def git(self, *args):
        result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def make_bins(self, names=ALL_TOOLS):
        """Fake executables that log argv and their working directory, and
        print a fixed version line."""
        self.bin.mkdir(exist_ok=True)
        for name in names:
            script = self.bin / name
            script.write_text(
                "#!/bin/sh\n"
                f"printf '%s %s\\n' \"$(basename \"$0\")\" \"$*\" >> {json.dumps(str(self.probe_log))}\n"
                f"printf 'cwd %s\\n' \"$(pwd)\" >> {json.dumps(str(self.probe_log))}\n"
                f"echo {json.dumps(FAKE_VERSIONS[name])}\n")
            script.chmod(0o755)

    def remove_bins(self, names):
        for name in names:
            (self.bin / name).unlink(missing_ok=True)

    def cfg(self, **over):
        values = {"integration_mode": "superpowers",
                  "integration_sources": {"ecc": str(self.sources / "ecc"),
                                          "superpowers": str(self.sources / "superpowers"),
                                          "ponytail": str(self.sources / "ponytail"),
                                          "pi_memory": str(self.pi_memory)},
                  "memory_dir": str(self.pi_memory),
                  "scratch_dir": str(self.scratch)}
        values.update(over)
        return Config(**values)

    def env(self, **over):
        env = {"HOME": str(self.home),
               "PATH": f"{self.npm_pi_root / 'bin'}:{self.bin}:/usr/bin:/bin",
               "CODEX_HOME": str(self.codex_home),
               "CLAUDE_CONFIG_DIR": str(self.claude_dir)}
        env.update(over)
        return env

    def resolve(self, host, mode, cfg=None, folder=None, env=None):
        patch = mock.patch.dict(os.environ, env or self.env(), clear=True)
        with patch:
            return manager_profile.resolve_profile(cfg or self.cfg(), host=host, mode=mode,
                                                   folder=folder or self.repo)

    def tree_state(self, *roots):
        state = {}
        for root in roots:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    state[str(path.relative_to(root))] = sha256(path.read_text())
        return state

    def probe_lines(self):
        if not self.probe_log.exists():
            return []
        return [line for line in self.probe_log.read_text().splitlines()
                if line and not line.startswith("cwd ")]

    def probe_cwds(self):
        if not self.probe_log.exists():
            return []
        return [line[len("cwd "):] for line in self.probe_log.read_text().splitlines()
                if line.startswith("cwd ")]


class ResolutionTests(ProfileTestCase):

    def test_profile_is_deterministic_and_secret_free(self):
        # Plant credentials in both host configurations.
        with open(self.codex_home / "config.toml", "a") as file:
            file.write('\n[mcp_servers.planted]\ncommand = "npx"\n'
                       'args = ["-y", "pkg", "--token", "sk-planted-codex-arg-77af01"]\n'
                       'env = { PLANTED_CODEX_TOKEN = "sk-planted-codex-env-5f2291" }\n')
        mcp = json.loads((self.claude_dir / ".claude.json").read_text())
        mcp["mcpServers"]["planted"] = {
            "type": "stdio", "command": "npx",
            "args": ["-y", "pkg", "--api-key", "sk-planted-claude-arg-2b7e60"],
            "env": {"PLANTED_CLAUDE_TOKEN": "sk-planted-claude-env-8d13c4"}}
        (self.claude_dir / ".claude.json").write_text(json.dumps(mcp))
        for host, mode, arg_secret, env_name, env_secret in (
                ("codex", "interactive", "sk-planted-codex-arg-77af01",
                 "PLANTED_CODEX_TOKEN", "sk-planted-codex-env-5f2291"),
                ("claude", "headless", "sk-planted-claude-arg-2b7e60",
                 "PLANTED_CLAUDE_TOKEN", "sk-planted-claude-env-8d13c4")):
            with self.subTest(host=host, mode=mode):
                first = self.resolve(host, mode)
                second = self.resolve(host, mode)
                dump_a = json.dumps(first, sort_keys=True)
                self.assertEqual(dump_a, json.dumps(second, sort_keys=True))
                self.assertNotIn(arg_secret, dump_a)
                self.assertNotIn(env_secret, dump_a)
                self.assertIn(env_name, dump_a)                 # the reference
                self.assertIn(sha256(env_secret), dump_a)       # the hash
                self.assertIn(sha256(arg_secret), dump_a)       # redacted argument hash

    def test_each_host_and_mode_resolves(self):
        for host in ("codex", "claude"):
            for mode in ("interactive", "headless"):
                with self.subTest(host=host, mode=mode):
                    profile = self.resolve(host, mode)
                    self.assertEqual(profile["profile_version"], 1)
                    self.assertEqual(profile["host"], host)
                    self.assertEqual(profile["mode"], mode)
                    # Plain JSON-serializable data.
                    self.assertEqual(json.loads(json.dumps(profile)), profile)
                    ids = {entry["id"] for entry in profile["integrations"]}
                    self.assertEqual(ids, INTEGRATION_IDS)
                    self.assertEqual({e["scope"] for e in profile["instruction_sources"]},
                                     {"project", "user"})
                    self.assertTrue(profile["host_cli"]["version"])
                    self.assertIn(str(self.repo), profile["permission_roots"]["writable"])
                    self.assertIn("hooks", profile)
                    self.assertTrue(all(set(l) == {"capability", "reason"}
                                        for l in profile["limitations"]))
                    self.assertEqual(profile["required_missing"], [])
                    self.assertIn("launch_surface", profile)

    def test_mcp_metadata_holds_references_not_values(self):
        codex = self.resolve("codex", "interactive")
        servers = {server["name"]: server for server in codex["mcp_servers"]}
        self.assertEqual(set(servers), {"basic-memory", "context7"})
        shape = servers["context7"]["argument_shape"]
        self.assertIn({"kind": "env_reference", "reference": "CONTEXT7_API_KEY"}, shape)
        self.assertTrue(servers["context7"]["launch_record_sha256"])
        dump = json.dumps(codex)
        self.assertNotIn("${", dump)
        claude = self.resolve("claude", "interactive")
        self.assertEqual({s["name"] for s in claude["mcp_servers"]},
                         {"basic-memory", "github"})
        github = {s["name"]: s for s in claude["mcp_servers"]}["github"]
        self.assertIn("GITHUB_PERSONAL_ACCESS_TOKEN",
                      {item["name"] for item in github["env"]})

    def test_credential_flag_forms_are_redacted(self):
        # Review round: any flag whose NAME carries a credential word
        # (key, token, secret, password, passwd, credential, auth) redacts its
        # value, in the separate-argument form and the --flag=value form.
        with open(self.codex_home / "config.toml", "a") as file:
            file.write('\n[mcp_servers.widened]\ncommand = "npx"\nargs = ['
                       '"--anthropic-api-key", "anthropic-planted-9f2715c3", '
                       '"--gh-token", "ghp_planted8d8e7f6a5b4c", '
                       '"--api-key=claude-planted-6d14e2", '
                       '"--mode=plain"]\n')
        profile = self.resolve("codex", "interactive")
        dump = json.dumps(profile)
        for planted in ("anthropic-planted-9f2715c3", "ghp_planted8d8e7f6a5b4c",
                        "claude-planted-6d14e2"):
            self.assertNotIn(planted, dump)
            self.assertIn(sha256(planted), dump)
        # A non-credential inline value stays a plain literal.
        self.assertIn("plain", dump)
        widened = {s["name"]: s for s in profile["mcp_servers"]}["widened"]
        kinds = [item["kind"] for item in widened["argument_shape"]]
        self.assertEqual(kinds.count("redacted"), 3)
        self.assertIn("literal", kinds)

    def test_permission_roots_read_side_is_explicit(self):
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                profile = self.resolve(host, "headless")
                self.assertIn("host_private", profile["permission_roots"]["read"])
                self.assertIn("host_private", profile["permission_roots"])
                self.assertIsInstance(profile["permission_roots"]["host_private"], list)

    def test_invalid_host_or_mode_raises(self):
        for host, mode in (("pi", "interactive"), ("claude", "batch"), ("", "interactive"),
                           ("codex", ""), ("Codex", "interactive"), ("codex", "Headless"),
                           (None, "interactive"), ("codex", None)):
            with self.subTest(host=host, mode=mode):
                with self.assertRaises(ValueError):
                    self.resolve(host, mode)


class ComparisonTests(ProfileTestCase):

    def test_compare_names_the_exact_capability(self):
        base = self.resolve("codex", "interactive")
        self.assertEqual(manager_profile.compare_profiles(base, copy.deepcopy(base)),
                         {"equal": True, "mismatches": []})
        cases = [
            (["mcp_servers", 1, "launch_record_sha256"], "0" * 64, "mcp:context7"),
            (["integrations", 6, "status"], "missing", "integration:rtk"),
            (["hooks", "trusted"], False, "hooks:trusted"),
            (["instruction_sources", 0, "sha256"], "1" * 64, "instructions:project"),
            (["launch_surface", "permission_prompts"], "none", "launch:permission_prompts"),
            (["permission_roots", "writable"], [], "permission_roots:writable"),
        ]
        for path, value, capability in cases:
            with self.subTest(capability=capability):
                mutated = copy.deepcopy(base)
                target = mutated
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                result = manager_profile.compare_profiles(base, mutated)
                self.assertFalse(result["equal"])
                self.assertEqual([m["capability"] for m in result["mismatches"]], [capability])
                mismatch = result["mismatches"][0]
                self.assertEqual(set(mismatch), {"capability", "interactive", "headless", "reason"})

    def test_interactive_versus_headless_names_only_launch_capabilities(self):
        # Stage 5 Task 1c (option A): the headless launch loads the user's
        # config, rules and MCP servers just like the interactive host, so a
        # codex comparison names only the prompt surface that really differs.
        interactive = self.resolve("codex", "interactive")
        headless = self.resolve("codex", "headless")
        result = manager_profile.compare_profiles(interactive, headless)
        self.assertFalse(result["equal"])
        self.assertEqual({m["capability"] for m in result["mismatches"]},
                         {"launch:permission_prompts"})
        # Claude keeps its MCP servers under the parity launch, but --restricted
        # ignores user/project/local settings files (verified offline from
        # claude 2.1.318 --help), so settings-defined hooks cannot run.
        interactive = self.resolve("claude", "interactive")
        headless = self.resolve("claude", "headless")
        result = manager_profile.compare_profiles(interactive, headless)
        self.assertEqual({m["capability"] for m in result["mismatches"]},
                         {"launch:hooks", "launch:permission_prompts"})

    def test_a_required_integration_missing_on_one_side_is_a_mismatch(self):
        interactive = self.resolve("claude", "interactive")
        headless = self.resolve("claude", "headless")
        for entry in headless["integrations"]:
            if entry["id"] == "superpowers":
                entry["status"] = "missing"
        headless["required_missing"] = ["superpowers"]
        result = manager_profile.compare_profiles(interactive, headless)
        capabilities = {m["capability"] for m in result["mismatches"]}
        self.assertIn("integration:superpowers", capabilities)


class MissingIntegrationTests(ProfileTestCase):

    def test_host_plugins_can_be_switched_off_by_project(self):
        project = self.repo / '.trypulacion' / 'config.json'
        project.parent.mkdir(exist_ok=True)
        project.write_text(json.dumps({'plugins': {'claude_mem': {'enabled': False},
                                                    'context_mode': {'enabled': False}}}))
        profile = self.resolve('claude', 'headless')
        self.assertFalse(profile['claude_mem']['enabled'])
        self.assertFalse(profile['context_mode']['enabled'])

    def test_disabled_host_plugins_are_not_in_manager_mcp_allowlist(self):
        project = self.repo / '.trypulacion' / 'config.json'
        project.parent.mkdir(exist_ok=True)
        project.write_text(json.dumps({'plugins': {'claude_mem': {'enabled': False},
                                                    'context_mode': {'enabled': False}}}))
        (self.claude_dir / '.claude.json').write_text(json.dumps({'mcpServers': {
            'context-mode': {'command': 'context-mode'}, 'claude-mem': {'command': 'claude-mem'},
            'other': {'command': 'other'}}}))
        profile = self.resolve('claude', 'headless')
        self.assertEqual([entry['name'] for entry in profile['mcp_servers']], ['other'])

    def test_missing_superpowers_does_not_hold_manager(self):
        sources = {"superpowers": str(self.sources / "gone")}
        profile = self.resolve("claude", "headless", cfg=self.cfg(integration_sources=sources))
        self.assertNotIn("superpowers", profile["required_missing"])

    def test_missing_ponytail_and_pi_memory_do_not_hold_manager(self):
        sources = {"ecc": str(self.sources / "ecc"), "superpowers": str(self.sources / "superpowers"),
                   "ponytail": str(self.sources / "gone"), "pi_memory": str(self.sources / "gone")}
        profile = self.resolve("claude", "headless", cfg=self.cfg(integration_sources=sources, memory_dir=None))
        self.assertNotIn("ponytail", profile["required_missing"])
        self.assertNotIn("pi_memory", profile["required_missing"])

    def test_missing_required_integration_is_reported_distinctly(self):
        self.remove_bins(("claude",))
        cfg = self.cfg(integration_sources={
            "ecc": str(self.sources / "ecc"), "superpowers": str(self.sources / "gone"),
            "ponytail": str(self.sources / "ponytail"), "pi_memory": str(self.pi_memory)})
        profile = self.resolve("claude", "headless", cfg=cfg)
        self.assertEqual(profile["required_missing"], ["claude"])
        self.assertEqual(profile["host_cli"]["status"], "missing")
        limited = {item["capability"] for item in profile["limitations"]}
        self.assertTrue(set(profile["required_missing"]).isdisjoint(limited))
        superpowers = next(e for e in profile["integrations"] if e["id"] == "superpowers")
        self.assertEqual(superpowers["status"], "missing")

    def test_missing_optional_tool_is_a_limitation_not_an_error(self):
        self.remove_bins(("rtk", "ocr", "context-mode", "basic-memory"))
        profile = self.resolve("codex", "interactive")
        self.assertEqual(profile["required_missing"], [])
        limited = {item["capability"] for item in profile["limitations"]}
        self.assertTrue({"rtk", "ocr", "context_mode"} <= limited)
        rtk = next(e for e in profile["integrations"] if e["id"] == "rtk")
        self.assertEqual(rtk["status"], "missing")
        # Basic Memory stays present through its configured shared notes root
        # even without the CLI; its version is simply not determinable.
        basic = next(e for e in profile["integrations"] if e["id"] == "basic_memory")
        self.assertEqual(basic["status"], "present")
        self.assertIsNone(basic["version"])

    def test_worker_output_filter_line_records_the_extension_probe(self):
        # Stage 5 (Task 6a review carry-over): the qualification line resolves
        # the filter the 6a spec's way — rtk >= 1.1.0 AND the extension probe
        # passes — and records the probe status it decided on. A qualified rtk
        # without probe evidence resolves to null, never to an enabled filter.
        from agent_harness import output_filters
        profile = self.resolve("codex", "headless")
        rtk = next(e for e in profile["integrations"] if e["id"] == "rtk")
        self.assertEqual(rtk["status"], "present")  # the fake rtk 1.4.2 qualifies
        resolved = profile["worker_output_filter"]
        self.assertIsNone(resolved["value"])
        self.assertEqual(resolved["probe"], "not_run")
        self.assertIn("extension probe: not_run", rtk["detail"])
        self.assertIn("probe", resolved["reason"])
        # A cached passing probe beside the configured scratch dir flips the
        # resolved value to "rtk", with the probe status recorded — and the
        # line names the Pi version the probe qualified against
        # (s5-pi-managed-install scope 4).
        cfg = self.cfg()
        cache = output_filters.probe_cache_path(cfg)
        cache.parent.mkdir(parents=True, exist_ok=True)
        output_filters.write_probe_cache(cache, {"status": "pass", "detail": "cached run",
                                                 "pi_version": "1.5.0"})
        profile = self.resolve("codex", "headless", cfg=cfg)
        resolved = profile["worker_output_filter"]
        self.assertEqual(resolved["value"], "rtk")
        self.assertEqual(resolved["probe"], "pass")
        rtk = next(e for e in profile["integrations"] if e["id"] == "rtk")
        self.assertIn("extension probe: pass", rtk["detail"])
        self.assertIn("Pi 1.5.0", rtk["detail"])
        # An unqualified rtk never resolves to "rtk", probe or not.
        self.remove_bins(("rtk",))
        profile = self.resolve("codex", "headless", cfg=cfg)
        self.assertIsNone(profile["worker_output_filter"]["value"])


class PiEntryTests(ProfileTestCase):
    """s5-pi-managed-install scope 5: the profile reports the installed Pi's
    version and layout through the one resolver — both layouts, fake worlds
    here, never the real ~/.pi."""

    def test_the_profile_reports_the_pi_version_and_layout(self):
        profile = self.resolve("codex", "headless")
        pi = next(e for e in profile["integrations"] if e["id"] == "pi")
        self.assertEqual(pi["status"], "present")
        self.assertEqual(pi["version"], "1.4.0-fixture")
        self.assertIn("npm-global", pi["detail"])
        self.assertFalse(pi["required"])

    def test_the_self_managed_layout_reports_its_version_and_release(self):
        cfg = self.cfg(pi_bin=str(self.managed_launcher))
        profile = self.resolve("claude", "headless", cfg=cfg)
        pi = next(e for e in profile["integrations"] if e["id"] == "pi")
        self.assertEqual(pi["status"], "present")
        self.assertEqual(pi["version"], "9.8.7")
        self.assertIn("self-managed", pi["detail"])
        self.assertIn("releases/9.8.7", pi["detail"])

    def test_an_unresolvable_pi_is_reported_never_hidden(self):
        cfg = self.cfg(pi_bin=str(self.root / "nowhere" / "pi"))
        profile = self.resolve("codex", "headless", cfg=cfg)
        pi = next(e for e in profile["integrations"] if e["id"] == "pi")
        self.assertEqual(pi["status"], "missing")
        self.assertIn("Pi", pi["detail"])
        self.assertEqual(profile["required_missing"], [])


class HooksOwnershipTests(ProfileTestCase):
    """Stage 5 Task 1c carry-over: _hooks must use the installer's ownership
    rule (hook_install's reserved marker prefix), never a substring match."""

    def test_a_foreign_command_mentioning_the_marker_is_not_an_installed_hook(self):
        foreign = {"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
            {"type": "command", "command": "echo trypulacion-hook-form=1 >/dev/null"},
            {"type": "command", "command": "printf '%s' trypulacion-hook-form=1"}]}]}}
        (self.codex_home / "hooks.json").write_text(json.dumps(foreign))
        (self.claude_dir / "settings.json").write_text(json.dumps(foreign))
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                profile = self.resolve(host, "headless")
                self.assertFalse(profile["hooks"]["installed"])
                self.assertEqual(profile["hooks"]["events"], [])

    def test_the_installer_prefix_is_owned(self):
        command = hook_install.hook_command(self.bin / "trypulacion-hook", "codex", "SessionStart")
        self.assertTrue(command.startswith(hook_install.MARKER_PREFIX))
        (self.codex_home / "hooks.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}))
        profile = self.resolve("codex", "headless")
        self.assertTrue(profile["hooks"]["installed"])
        self.assertEqual(profile["hooks"]["events"], ["SessionStart"])


class HoldReasonTests(ProfileTestCase):
    """Stage 5 Task 1c: what must hold a headless launch, with the exact
    capability and an actionable fix in every message."""

    def test_clean_profiles_hold_nothing(self):
        (self.codex_home / "hooks.json").unlink()  # no installed hooks: nothing to trust
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                self.assertEqual(manager_profile.hold_reasons(self.resolve(host, "headless")), [])

    def test_missing_required_integration_names_the_capability_and_the_fix(self):
        (self.codex_home / "hooks.json").unlink()  # isolates the one hold under test
        cfg = self.cfg(integration_sources={
            "ecc": str(self.sources / "ecc"), "superpowers": str(self.sources / "gone"),
            "ponytail": str(self.sources / "ponytail"), "pi_memory": str(self.pi_memory)})
        profile = self.resolve("codex", "headless", cfg=cfg)
        self.assertEqual(profile["required_missing"], [])
        holds = manager_profile.hold_reasons(profile)
        self.assertEqual(holds, [])

    def test_missing_host_cli_names_the_capability_and_the_fix(self):
        self.remove_bins(("claude",))
        profile = self.resolve("claude", "headless")
        self.assertEqual(profile["required_missing"], ["claude"])
        holds = manager_profile.hold_reasons(profile)
        self.assertEqual(len(holds), 1)
        self.assertIn("claude", holds[0])
        self.assertIn("claude_bin", holds[0])

    def test_untrusted_installed_hooks_hold_codex_but_not_claude(self):
        # Codex runs hooks only after the user trusts them; offline that state
        # is unknowable, so installed hooks hold the launch with the fix.
        profile = self.resolve("codex", "headless")
        self.assertTrue(profile["hooks"]["installed"])
        self.assertIsNone(profile["hooks"]["trusted"])
        holds = manager_profile.hold_reasons(profile)
        self.assertEqual(len(holds), 1)
        self.assertIn("hooks", holds[0])
        self.assertIn("/hooks", holds[0])
        # Claude settings-resident hooks run without a separate trust grant.
        profile = self.resolve("claude", "headless")
        self.assertTrue(profile["hooks"]["installed"])
        self.assertTrue(profile["hooks"]["trusted"])
        self.assertEqual(manager_profile.hold_reasons(profile), [])

    def test_profile_hash_is_stable_and_content_addressed(self):
        profile = self.resolve("codex", "headless")
        digest = manager_profile.profile_hash(profile)
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(manager_profile.profile_hash(copy.deepcopy(profile)), digest)
        mutated = copy.deepcopy(profile)
        mutated["mcp_servers"][0]["launch_record_sha256"] = "0" * 64
        self.assertNotEqual(manager_profile.profile_hash(mutated), digest)


class ProbeWorkingDirectoryTests(ProfileTestCase):
    """Stage 5 Task 1c correction round: the resolver's version probes run in a
    short-lived neutral working directory beside the caller-isolated host
    configuration (or the configured scratch), never in the caller's own
    working directory, and leave nothing behind."""

    def test_probes_run_in_a_neutral_directory_beside_the_isolated_config(self):
        def names():
            return sorted(p.name for p in self.root.iterdir() if p.name != "probes.log")
        before = names()
        self.resolve("codex", "headless")
        cwds = self.probe_cwds()
        self.assertTrue(cwds)
        for cwd in cwds:
            self.assertTrue(Path(cwd).is_relative_to(self.root), cwd)
            self.assertNotEqual(Path(cwd), Path.cwd())
        # Nothing the probes created survives the resolution.
        self.assertEqual(names(), before)

    def test_probes_use_the_configured_scratch_without_an_isolated_config(self):
        scratch = self.root / "controller-scratch"
        scratch.mkdir()
        cfg = self.cfg(scratch_dir=str(scratch))
        env = self.env()
        env.pop("CODEX_HOME")  # the default-home fallback path
        self.resolve("codex", "headless", cfg=cfg, env=env)
        for cwd in self.probe_cwds():
            self.assertTrue(Path(cwd).is_relative_to(scratch), cwd)
        self.assertEqual([p.name for p in scratch.iterdir()], [])


class ReadOnlyTests(ProfileTestCase):

    def test_discovery_never_writes_or_launches_a_model(self):
        watched = (self.codex_home, self.claude_dir, self.repo)
        before = self.tree_state(*watched)
        for host in ("codex", "claude"):
            for mode in ("interactive", "headless"):
                self.resolve(host, mode)
        self.assertEqual(self.tree_state(*watched), before)
        lines = self.probe_lines()
        self.assertTrue(lines)
        for line in lines:
            argv = tuple(line.split())
            self.assertIn(argv, WHITELISTED_PROBES, f"unwhitelisted probe: {argv}")


if __name__ == "__main__":
    unittest.main()
