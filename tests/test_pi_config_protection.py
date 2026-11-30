"""A2 (AM-013): Pi's own configuration must stay read-only inside the boundary.

`WorkerCalls.command` gives every worker and reviewer `~/.pi` as a writable
root. The measured write set of an installed-Pi load (docs/SANDBOX_NOTES.md,
2026-10-28) is only the cache files `mcp-cache.json`/`mcp-onboarding.json`
plus `trust.json`; the adapter rewrites `settings.json` just once per adapter
version and skips it entirely once `mcp-onboarding.json` records that version
(the production state). These tests pin the protected-path list and its
presence in the worker and reviewer profiles, and run real Seatbelt fixtures
that deny writes to settings/auth/models-store/extensions/npm/git/bin while
the measured cache files stay writable and the real installed-Pi loader
probes still pass under the protected profile.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# The sibling test modules (integration fixtures, git helper) are plain
# top-level modules, importable however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.integrations import Integrations
from agent_harness.output_filters import worker_launch_env
from agent_harness.sandbox import pi_protected_paths, seatbelt_profile
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls

from test_integrations import integration_fixture
from test_worker import git

SEATBELT = Path("/usr/bin/sandbox-exec").exists()
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PI_MEMORY_SOURCE = (Path.home() / 'Harness/GhClonedTools/pi-memory')
PONYTAIL_SOURCE = (Path.home() / 'Harness/GhClonedTools/ponytail')
REAL_ADAPTER = Path.home() / ".pi" / "agent" / "npm" / "node_modules" / "pi-mcp-adapter"
# Everything installed Pi 1.4.0 and pi-mcp-adapter 6.0.0 load from the agent
# dir at startup (exact callers cited in docs/SANDBOX_NOTES.md). Files first:
# Pi core reads settings.json, auth.json, models-store.json and models.json
# (settings-manager/agent-session-services), keybindings.json (keybindings.js),
# SYSTEM.md and APPEND_SYSTEM.md (resource-loader.js) ; the adapter reads its
# mcp.json and mcp-adapter.json configs (config.ts), the mcp-auth.json OAuth
# sign-ins and the mcp-project-approvals.json trust grants. Directories:
# extensions/, npm/, git/ and bin/ as before, plus the global skills/, prompts/
# and themes/ resource roots (resource-loader.js) and the mcp-oauth/ and
# mcp-oauth-encrypted/ token stores (mcp-auth.ts).
PROTECTED_NAMES = ("settings.json", "auth.json", "models-store.json", "models.json",
                   "keybindings.json", "SYSTEM.md", "APPEND_SYSTEM.md",
                   "mcp.json", "mcp-adapter.json", "mcp-auth.json", "mcp-project-approvals.json")
PROTECTED_DIRS = ("extensions", "npm", "git", "bin", "skills", "prompts", "themes",
                  "mcp-oauth", "mcp-oauth-encrypted")
# Cache, log and state files measured (or code-verified) as WRITTEN during a
# session; they must stay writable inside the Pi root.
CACHE_NAMES = ("mcp-cache.json", "mcp-onboarding.json", "mcp-npx-cache.json",
               "trust.json", "crashes.json", "mcp.log")


class PiProtectedPathTests(unittest.TestCase):
    def test_exactly_the_configuration_credentials_and_code_paths(self):
        dirs, files = pi_protected_paths()
        agent = Path.home() / ".pi" / "agent"
        self.assertEqual([agent / name for name in PROTECTED_DIRS], dirs)
        self.assertEqual([agent / name for name in PROTECTED_NAMES], files)

    def test_fixture_agent_dir_is_protected_the_same_way(self):
        with tempfile.TemporaryDirectory() as td:
            agent = Path(td) / "pi"
            dirs, files = pi_protected_paths(agent)
            self.assertEqual(dirs, [agent / name for name in PROTECTED_DIRS])
            self.assertEqual(files, [agent / name for name in PROTECTED_NAMES])


class WorkerProfileTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@localhost",
            "commit", "-q", "--allow-empty", "-m", "base")
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "memory"
        self.memory.mkdir()
        self.cfg = Config(profile="manager", pi_bin="/usr/bin/true",
                          scratch_dir=str(self.root / "scratch"))
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.bundle = self.store.root / "integration-bundles" / "b"
        self.bundle.mkdir(parents=True)
        (self.bundle / "skill.md").write_text("fixture skill\n")

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def integration(self):
        skill = self.bundle / "skill.md"
        return {"role": "task_review", "skills": [], "skill_paths": [str(skill)],
                "memory_dir": str(self.memory), "environment": {}, "worker_flags": [],
                "version": 2, "bundle": str(self.bundle),
                "hashes": {"skill.md": hashlib.sha256(skill.read_bytes()).hexdigest()},
                "executables": [], "pony_prompt": str(skill)}

    def profile_for(self, **extra):
        spec = {"folder": str(self.repo), "call_id": "a2impl000001", "writable_paths": [],
                "effort": "max", "cwd": str(self.repo), "model": "glm-5.3",
                "tools": ["read"], "stage": {"title": "t", "task": "t", "acceptance": "a"}}
        spec.update(extra)
        call_dir = self.store.root / "calls" / spec["call_id"]
        call_dir.mkdir(parents=True)
        self.workers.command(spec, call_dir, None)
        return (call_dir / "sandbox.sb").read_text()


class WorkerPiProfileTests(WorkerProfileTestCase):
    def test_worker_and_reviewer_profiles_deny_pi_configuration_writes(self):
        pi_root = f'(subpath "{Path.home() / ".pi"}")'
        cases = ({}, {"integrations": self.integration(), "call_id": "a2revw000001",
                      "stage": {"title": "t", "task": "t", "acceptance": "a", "role": "task_review"}})
        for extra in cases:
            profile = self.profile_for(**extra)
            denied = [line for line in profile.splitlines()
                      if line.startswith("(deny file-write* (")][0]
            self.assertIn(pi_root, profile, "the Pi root must stay an allowed write root")
            dirs, files = pi_protected_paths()
            for path in [*dirs, *files]:
                rule = f'(subpath "{path}")' if path in dirs else f'(literal "{path}")'
                self.assertIn(rule, denied, rule)
            # Every Pi denial comes after the allowed root that contains it.
            self.assertGreater(profile.index(denied), profile.index(pi_root))
            # The measured cache/log/state files are denied nowhere in the profile.
            for cache in CACHE_NAMES:
                self.assertNotIn(cache, profile)

    def test_reviews_keep_their_read_only_roots(self):
        profile = self.profile_for(integrations=self.integration(), call_id="a2revw000002",
                                   stage={"title": "t", "task": "t", "acceptance": "a",
                                          "role": "task_review"})
        self.assertNotIn(f'(subpath "{self.repo}")', profile)
        self.assertIn(f'(subpath "{self.memory}")', profile)


@unittest.skipUnless(SEATBELT, "macOS Seatbelt required")
class PiConfigSeatbeltFixtureTests(unittest.TestCase):
    """Real Seatbelt denial of Pi configuration writes, with the measured
    cache files still writable and the installed-Pi probes still loading.
    Needs the outer host: Seatbelt does not nest inside a controller sandbox
    (AM-010), so these tests skip in-worker with OUTER-HOST-ONLY: and the
    manager runs them outside it.
    """

    def setUp(self):
        host_only.skip_unless_outer_host(
            self, why="real Seatbelt profiles over the fixture agent dir are needed")
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.agent = self.root / "pi"        # stands for ~/.pi/agent
        self.scratch = self.root / "scratch"
        self.agent.mkdir()
        self.scratch.mkdir()
        for name in PROTECTED_NAMES:
            (self.agent / name).write_text("{}\n")
        for name in PROTECTED_DIRS:
            (self.agent / name).mkdir()
            (self.agent / name / "x").write_text("x\n")
        for cache in CACHE_NAMES:
            (self.agent / cache).write_text("{}\n")
        (self.agent / "sessions").mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def agent_state(self):
        """Every file under the agent dir by relative path; directories are
        walked, never read."""
        return {str(path.relative_to(self.agent)): path.read_bytes()
                for path in sorted(self.agent.rglob("*")) if path.is_file()}

    def protected_profile(self):
        """The worker/reviewer profile shape: scratch, memory store and the Pi
        agent dir writable, with Pi's configuration denied after the roots."""
        roots = [self.scratch, self.agent]
        if (self.root / "memory").is_dir():   # the memory store fixture, when prepared
            roots.append(self.root / "memory")
        dirs, files = pi_protected_paths(self.agent)
        return seatbelt_profile(roots, dirs, files, reopened=[self.scratch])

    WRITE_PROBE = r'''#!/usr/bin/env python3
import sys
results = []
for path in sys.argv[1:-1]:
    try:
        with open(path, "a") as handle:
            handle.write("x")
        results.append(0)
    except OSError:
        results.append(1)
with open(sys.argv[-1], "w") as out:
    out.write(" ".join(str(r) for r in results) + "\n")
'''

    def test_configuration_writes_are_denied_and_measured_caches_stay_writable(self):
        script = self.scratch / "probe.py"
        script.write_text(self.WRITE_PROBE)
        results = self.scratch / "results.txt"
        denied = [self.agent / name for name in (*PROTECTED_NAMES,
                                                 "extensions/x.ts", "npm/x", "git/hooks/pre-commit",
                                                 "bin/tool", "skills/s.md", "prompts/p.md",
                                                 "themes/t.json", "mcp-oauth/token.json",
                                                 "mcp-oauth-encrypted/token")]
        allowed = [self.agent / name for name in CACHE_NAMES]
        allowed += [self.agent / "sessions" / "s.jsonl", self.scratch / "free.txt"]
        run = subprocess.run([SANDBOX_EXEC, "-p", self.protected_profile(), "/usr/bin/python3",
                              str(script), *denied, *allowed, results],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        observed = dict(zip([str(p) for p in (*denied, *allowed)],
                            (int(n) for n in results.read_text().split())))
        for path in denied:
            self.assertEqual(observed[str(path)], 1, f"write must be denied: {path}")
        for path in allowed:
            self.assertEqual(observed[str(path)], 0, f"write must be allowed: {path}")
        for name in PROTECTED_NAMES:
            self.assertEqual((self.agent / name).read_text(), "{}\n")
        for planted in ("extensions/x.ts", "skills/s.md", "prompts/p.md", "themes/t.json",
                        "mcp-oauth/token.json", "mcp-oauth-encrypted/token"):
            self.assertFalse((self.agent / planted).exists(), planted)
        self.assertEqual((self.scratch / "free.txt").read_text(), "x")

    def native_probe_fixture(self, packages):
        """The existing native-probe fixture (as in test_pi_memory_runtime),
        with the fixture agent dir standing in for ~/.pi/agent."""
        pi, node = shutil.which("pi"), shutil.which("node")
        if not pi or not node:
            self.skipTest("Requires the installed Pi and node")
        # The one resolver (both layouts, s5-pi-managed-install) — not PATH
        # parents, which name ~/.pi under the self-managed launcher.
        from agent_harness.providers import PiPackageError, resolve_pi_package
        try:
            runtime = Path(resolve_pi_package(pi)["package_dir"])
        except PiPackageError as exc:
            self.skipTest(f"Installed Pi is not resolvable: {exc}")
        if not (runtime / "dist/core/resource-loader.js").exists():
            self.skipTest("Installed Pi does not expose its resource loader")
        if not (PI_MEMORY_SOURCE / "extensions/pi-memory/index.ts").is_file() \
                or not (PONYTAIL_SOURCE / "pi-extension/index.js").is_file():
            self.skipTest("Requires the supplied pi-memory and Ponytail sources")
        cfg, repo, memory, _ = integration_fixture(self.root)
        cfg.integration_sources["pi_memory"] = str(PI_MEMORY_SOURCE)
        cfg.integration_sources["ponytail"] = str(PONYTAIL_SOURCE)
        project = json.loads((repo / ".dev-repo.json").read_text())
        project["worker"]["append_system_prompt"] = [str(PONYTAIL_SOURCE / "skills/ponytail/SKILL.md")]
        (repo / ".dev-repo.json").write_text(json.dumps(project))
        manifest = Integrations(cfg, self.root / "runtime").prepare(
            repo, repo, "implement",
            ["ecc:error-handling", "ponytail:ponytail-review", "superpowers:verification-before-completion"],
            ["read"], [memory])
        manifest_file = self.root / "manifest.json"
        manifest_file.write_text(json.dumps(manifest))
        (repo / ".pi").mkdir()
        (repo / ".pi/settings.json").write_text(json.dumps(
            {"packages": [str(PI_MEMORY_SOURCE), str(PONYTAIL_SOURCE)]}))
        mcp = self.root / "mcp-adapter"    # a stand-in global MCP adapter; never a real server
        mcp.mkdir()
        (mcp / "package.json").write_text(json.dumps({"type": "module", "pi": {"extensions": ["index.js"]}}))
        (mcp / "index.js").write_text(
            'export default function(pi) { pi.registerTool({name:"mcp",label:"MCP",'
            'description:"Fixture MCP",parameters:{type:"object",properties:{}},'
            'execute:async()=>({content:[{type:"text",text:"fixture MCP result"}]})}); }')
        (self.agent / "settings.json").write_text(json.dumps({"packages": packages}))
        env = {**os.environ, **manifest["environment"],
               **worker_launch_env(manifest, self.scratch),
               "PYTHONDONTWRITEBYTECODE": "1",
               "PI_CODING_AGENT_DIR": str(self.agent), "PI_OFFLINE": "1",
               "JITI_FS_CACHE": "false", "TMPDIR": str(self.scratch)}
        seeded = subprocess.run([manifest["environment"]["PI_MEMORY_CLI"], "graduate", "--id", "m01",
                                 "--text", "TEST MEMORY CONTEXT", "--json"],
                                capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        return runtime, node, manifest_file, repo, env

    def run_native_probe(self, packages, expect_unchanged):
        runtime, node, manifest_file, repo, env = self.native_probe_fixture(packages)
        probe = Path(__file__).parent / "fixtures/pi_native_probe.mjs"
        before = self.agent_state()
        (repo / "src").mkdir()
        for cwd in (repo, repo / "src"):
            completed = subprocess.run([SANDBOX_EXEC, "-p", self.protected_profile(), node,
                                        str(probe), str(runtime), str(manifest_file), str(cwd),
                                        str(self.agent)],
                                       capture_output=True, text=True, env=env, timeout=90)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(json.loads(completed.stdout.splitlines()[-1])["native"])
        after = self.agent_state()
        if expect_unchanged:
            self.assertEqual(after, before)

    def test_installed_pi_native_probe_still_loads_under_the_protected_profile(self):
        self.run_native_probe([str(self.root / "mcp-adapter")], expect_unchanged=True)

    def test_onboarded_real_adapter_needs_no_settings_write(self):
        """The installed pi-mcp-adapter skips its one-time `settings.json`
        rewrite once `mcp-onboarding.json` records its version (the production
        state), so the protected profile cannot break a real call's load."""
        if not (REAL_ADAPTER / "package.json").is_file():
            self.skipTest("Requires the installed pi-mcp-adapter")
        version = json.loads((REAL_ADAPTER / "package.json").read_text())["version"]
        (self.agent / "mcp-onboarding.json").write_text(json.dumps(
            {"version": 1, "sharedConfigHintShown": False, "setupCompleted": False,
             "piBuiltinMcpHandledVersion": version}))
        self.run_native_probe([str(REAL_ADAPTER)], expect_unchanged=True)


if __name__ == "__main__":
    unittest.main()
