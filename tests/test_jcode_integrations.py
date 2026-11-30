"""B4: integrations on the optional jcode worker runtime.

Pure bundle/home tests (no sandbox needed) cover what Integrations.prepare
bundles for jcode, the deterministic prompt overlay, the per-call JCODE_HOME
pinning and every tamper refusal; focused fake-jcode calls through
WorkerCalls cover the launch wiring, reviewer restrictions and the headless
worker_runtime stage field. Finished sandboxed runs need the outer host
(AM-010) and carry the OUTER-HOST-ONLY marker; the manager also runs the
installed-jcode acceptance checks after the B3 merge.
"""
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only
import test_harness as legacy

from agent_harness import cli
from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.integrations import IntegrationError, Integrations, JCODE_OVERLAY, verify_jcode_home
from agent_harness.jcode import JcodeSetupError, config_toml
from agent_harness.providers import ProviderError
from agent_harness.sandbox import child_env
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_integrations import integration_fixture
from test_worker import FolderTestCase, git

FAKE_KEY = "zai-fake-key-b4"

# A fake jcode whose ndjson stream is exactly the shape B1 measured and the
# strict B3 parser expects: a start event carrying the session/provider/model
# identity, the answer as text_delta, a final message_end with stop_reason
# "stop" and a done event with the full text. It records what it saw in its
# isolated home so tests can prove the pinned wiring the child really got.
FAKE_JCODE = '''#!/usr/bin/env python3.14
import json, os, sys
if len(sys.argv) > 1 and sys.argv[1] == "version":
    print(json.dumps({"version": "v0.99.1 (7206efd0c)", "semver": "0.99.1", "base_semver": "0.99.1",
                      "update_semver": "0.99.1", "git_hash": "7206efd0c", "release_build": True}))
    sys.exit(0)
home = os.environ["JCODE_HOME"]
prompt = sys.argv[-1]
repair = "could not read your final report" in prompt
if repair:
    # Recovery Task 1: the repair keeps only its scratch (the isolated home and
    # session live there); a source write must be denied by its profile.
    attempts = {}
    try:
        open("repair-write.txt", "w").write("x")
        attempts["source"] = "written"
    except OSError as exc:
        attempts["source"] = "denied: " + str(exc.strerror)
    open(os.path.join(os.environ["TMPDIR"], "repair-attempts.json"), "w").write(json.dumps(attempts))
def emit(event):
    print(json.dumps(event), flush=True)
with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
    files = {}
    for root, _dirs, names in os.walk(home):
        for name in names:
            path = os.path.join(root, name)
            with open(path, "rb") as handle:
                files[os.path.relpath(path, home)] = handle.read().decode("utf-8", "replace")
    json.dump({"argv": sys.argv, "cwd": os.getcwd(),
               "env": dict(os.environ), "home_files": files}, seen)
sessions = os.path.join(home, "sessions")
os.makedirs(sessions, exist_ok=True)
sid = "sess-b4"
with open(os.path.join(sessions, sid + ".json"), "w") as session:
    json.dump({"session_id": sid, "messages": []}, session)
role = os.environ.get("AGENT_MANAGER_ROLE", "implement")
report = {"report_version": "2", "role": role, "summary": "jcode integrated run", "complete": True,
          "status": "done", "questions": [], "risks": "none",
          "checks": [{"command": "read assigned skill", "passed": True, "evidence": "pinned bytes"}]}
if role in ("task_review", "final_review"):
    report.update(spec_verdict="pass", quality_verdict="pass", findings=[],
                  reviewed_base="base", reviewed_head="head")
text = json.dumps(report)
try:
    malformed_first = open(os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])),
                                        "jcode-report-mode")).read().strip() == "malformed-first"
except OSError:
    malformed_first = False
if malformed_first and not repair:
    text = "Work complete. My final report follows.\\n" + text
emit({"type": "start", "session_id": sid, "provider": "zai-harness", "model": "glm-5.3-flash"})
emit({"type": "text_delta", "text": text})
emit({"type": "message_end", "stop_reason": "stop"})
emit({"type": "done", "text": text, "session_id": sid, "provider": "zai-harness",
      "model": "glm-5.3-flash", "stop_reason": "stop",
      "usage": {"input_tokens": 10, "output_tokens": 5}})
'''

# Worker runners are detached on purpose and outlive the Popen that started them.
warnings.filterwarnings("ignore", message=r"subprocess \d+ is still running", category=ResourceWarning)

SELECTED = ["ecc:error-handling", "ponytail:ponytail-review"]
# Home-relative pin key -> bundle-relative pinned source, for the selection
# the fixtures below build (one ECC skill with referenced files, one helper).
PINNED_SOURCES = {"prompt-overlay.md": "prompt-overlay.md",
                  "skills/error-handling/SKILL.md": "ecc/skills/error-handling/SKILL.md",
                  "skills/error-handling/deep/reference.md": "ecc/skills/error-handling/deep/reference.md",
                  "skills/error-handling/run.sh": "ecc/skills/error-handling/run.sh",
                  "skills/ponytail-review/SKILL.md": "ponytail/skills/ponytail-review/SKILL.md"}


def add_referenced_files(cfg):
    """A selected skill with referenced support files, one executable."""
    skill = Path(cfg.integration_sources["ecc"]) / "skills" / "error-handling"
    (skill / "deep").mkdir()
    (skill / "deep" / "reference.md").write_text("referenced guidance\n")
    script = skill / "run.sh"
    script.write_text("#!/bin/sh\necho checked\n")
    script.chmod(0o755)
    return skill


class JcodeBundleTests(unittest.TestCase):
    """What prepare() bundles for jcode: pure controller-side, no sandbox."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        self.cfg.scratch_dir = str(self.root / 'scratch')
        patcher = mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.integrations = Integrations(self.cfg, self.root / "runtime")
        self.skill = add_referenced_files(self.cfg)

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self, runtime="jcode", **changes):
        options = {"folder": self.repo, "repository": self.repo, "role": "implement",
                   "skills": list(SELECTED), "tools": ["read", "bash"], "grants": [],
                   "runtime": runtime}
        options.update(changes)
        return self.integrations.prepare(**options)

    def test_pi_bundle_and_requirements_are_unchanged_when_runtime_omitted(self):
        default = self.integrations.prepare(self.repo, self.repo, "implement", SELECTED,
                                             ["read", "bash"], [self.memory])
        explicit = self.integrations.prepare(self.repo, self.repo, "implement", SELECTED,
                                             ["read", "bash"], [self.repo, self.memory], runtime="pi")
        self.assertEqual(default["bundle"], explicit["bundle"])
        self.assertEqual(default["worker_flags"], explicit["worker_flags"])
        self.assertEqual(default["tools"], ["read", "bash", "remember", "recall", "mcp"])
        self.assertEqual(default["extension_policy"], "native")
        self.assertTrue(default["native_extensions"])
        self.assertEqual(default["worker_runtime"], "pi")
        self.assertEqual(default["memory_dir"], str(self.memory))
        self.assertEqual(default["environment"]["PI_MEMORY_DIR"], str(self.memory))
        bundle = Path(default["bundle"])
        for pinned in ("harness-mapping.md", "ponytail.txt", "pi-memory/bin/memory", "memory-cli",
                       "superpowers/skills/using-superpowers/SKILL.md",
                       "ecc/skills/change-impact/SKILL.md"):
            self.assertTrue((bundle / pinned).is_file(), pinned)

    def test_pi_worker_roles_run_without_missing_pi_memory_source(self):
        shutil.rmtree(Path(self.cfg.integration_sources.pop("pi_memory")))
        for role in ("investigate", "implement", "verify", "task_review", "final_review"):
            with self.subTest(role=role):
                result = self.prepare(runtime="pi", role=role, tools=["read"], grants=[self.memory])
                self.assertIsNone(result["memory_dir"])
                self.assertNotIn("remember", result["tools"])
                self.assertNotIn("recall", result["tools"])
                self.assertNotIn("pi_memory", result["sources"])
                self.assertTrue(any("pi_memory" in warning for warning in result["warnings"]))
        # The catalogue and jcode planning also work without that source.
        entries, _, _ = self.integrations.task_catalogue(self.repo, self.repo)
        self.assertTrue(any(entry["id"] == "ecc:error-handling" for entry in entries))

    def test_jcode_needs_no_memory_source_grant_or_tools(self):
        shutil.rmtree(Path(self.cfg.integration_sources.pop("pi_memory")))
        self.cfg.memory_dir = None
        result = self.prepare(grants=[])
        self.assertEqual(result["worker_runtime"], "jcode")
        self.assertIsNone(result["memory_dir"])
        self.assertEqual(result["tools"], ["read", "bash"])
        self.assertEqual(result["environment"], {})
        self.assertEqual(result["worker_flags"], [])
        self.assertEqual(result["native_extensions"], [])
        self.assertEqual(result["extension_policy"], "none")
        for banned in ("harness-mapping.md", "ponytail.txt", "memory-cli",
                       "pi-memory/bin/memory"):
            self.assertNotIn(banned, result["hashes"])

    def test_jcode_bundle_pins_only_selected_skills_and_referenced_files(self):
        result = self.prepare()
        self.assertEqual(result["skills"], SELECTED)
        self.assertEqual(set(result["hashes"]), set(PINNED_SOURCES.values()))
        self.assertEqual(result["executables"], ["ecc/skills/error-handling/run.sh"])
        self.assertNotIn("ecc/skills/change-impact/SKILL.md", result["hashes"])
        self.assertNotIn("superpowers/skills/using-superpowers/SKILL.md", result["hashes"])
        bundle = Path(result["bundle"])
        self.assertEqual((bundle / "ecc/skills/error-handling/SKILL.md").read_bytes(),
                         (self.skill / "SKILL.md").read_bytes())
        self.assertEqual((bundle / "ecc/skills/error-handling/deep/reference.md").read_text(),
                         "referenced guidance\n")
        self.assertTrue(stat.S_IMODE((bundle / "ecc/skills/error-handling/run.sh").stat().st_mode) & 0o111)
        # Deterministic: same selections and sources, same bundle id and bytes.
        again = self.prepare()
        self.assertEqual(again["bundle"], result["bundle"])
        self.assertEqual(again["hashes"], result["hashes"])
        self.assertEqual((bundle / JCODE_OVERLAY).read_bytes(),
                         (Path(again["bundle"]) / JCODE_OVERLAY).read_bytes())

    def test_jcode_overlay_is_the_full_ponytail_baseline_plus_runtime_mapping(self):
        result = self.prepare()
        overlay = (Path(result["bundle"]) / JCODE_OVERLAY).read_text()
        self.assertIn("PONYTAIL MODE ACTIVE — level: full", overlay)
        self.assertIn("Original ponytail guidance.", overlay)
        self.assertIn("Harness policy: keep the assigned role, tools, and JSON report contract.", overlay)
        for marker in ("glm-5.3-flash", "agentgrep", "intent", "mode \"find\"",
                       "no remember/recall memory tools, no mcp", "apply_patch is not admitted"):
            self.assertIn(marker, overlay)
        self.assertNotIn("pi-memory", overlay)
        self.assertNotIn("PI_MEMORY_CLI", overlay)

    def test_superpowers_dependencies_close_over_selected_skills_only(self):
        result = self.prepare(skills=["superpowers:systematic-debugging"])
        self.assertEqual(set(result["skills"]), {"superpowers:systematic-debugging",
                                                 "superpowers:test-driven-development",
                                                 "superpowers:verification-before-completion"})
        self.assertEqual(set(result["hashes"]),
                         {"prompt-overlay.md",
                          "superpowers/skills/systematic-debugging/SKILL.md",
                          "superpowers/skills/test-driven-development/SKILL.md",
                          "superpowers/skills/verification-before-completion/SKILL.md"})

    def test_jcode_refuses_memory_mcp_and_graph_selections_clearly(self):
        for tool in ("remember", "recall", "mcp", "graph_query"):
            with self.subTest(tool=tool), self.assertRaisesRegex(IntegrationError, tool):
                self.prepare(tools=["read", tool])
        with self.assertRaisesRegex(IntegrationError, "graphify-query") as caught:
            self.prepare(skills=["harness:graphify-query"])
        self.assertIn("pi runtime", str(caught.exception))
        # Review roles stay read-only exactly as on Pi.
        with self.assertRaisesRegex(IntegrationError, "read-only"):
            self.prepare(role="task_review", tools=["read", "bash"])
        reviewer = self.prepare(role="task_review", tools=["read", "grep", "find", "ls"])
        self.assertEqual(reviewer["tools"], ["read", "grep", "find", "ls"])


class JcodeHomePinTests(unittest.TestCase):
    """The per-call home pin: install, verify and every tamper refusal."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        self.cfg.scratch_dir = str(self.root / 'scratch')
        patcher = mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.integrations = Integrations(self.cfg, self.root / "runtime")
        add_referenced_files(self.cfg)
        self.manifest = self.integrations.prepare(self.repo, self.repo, "implement", SELECTED,
                                                  ["read", "bash"], [], runtime="jcode")
        self.home = self.root / "calls" / "c1" / "jcode-home"
        self.pinned = self.integrations.install_jcode_home(self.home, self.manifest)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "marker").write_text("precious bytes\n")

    def tearDown(self):
        self.temp.cleanup()

    def test_valid_unchanged_home_verifies(self):
        # Regression: both sides of the skills comparison must use the same
        # home-relative paths, or a valid unchanged tree was refused.
        verify_jcode_home(self.home, self.pinned)
        self.assertEqual(set(self.pinned), set(PINNED_SOURCES))
        bundle = Path(self.manifest["bundle"])
        for home_key, bundle_key in PINNED_SOURCES.items():
            self.assertEqual((self.home / home_key).read_bytes(), (bundle / bundle_key).read_bytes(),
                             home_key)
            self.assertEqual(self.pinned[home_key], self.manifest["hashes"][bundle_key])
        self.assertTrue(stat.S_IMODE((self.home / "skills/error-handling/run.sh").stat().st_mode) & 0o111)

    def test_changed_missing_or_extra_home_content_refuses(self):
        skill = self.home / "skills/error-handling/SKILL.md"
        original = skill.read_bytes()
        for damage in ("change", "remove", "extra"):
            with self.subTest(damage=damage):
                try:
                    if damage == "change":
                        skill.write_bytes(b"tampered\n")
                    elif damage == "remove":
                        skill.unlink()
                    else:
                        (self.home / "skills/error-handling/extra.md").write_text("extra\n")
                    with self.assertRaisesRegex(JcodeSetupError, "changed"):
                        verify_jcode_home(self.home, self.pinned)
                finally:
                    if damage == "change" or damage == "remove":
                        skill.write_bytes(original)
                    else:
                        (self.home / "skills/error-handling/extra.md").unlink()
        verify_jcode_home(self.home, self.pinned)

    def test_symlinked_leaf_parent_or_skills_dir_refuses_even_with_matching_bytes(self):
        # Leaf symlink to a byte-identical outside copy.
        leaf = self.home / "skills/error-handling/SKILL.md"
        original = leaf.read_bytes()
        outside_copy = self.outside / "SKILL.md"
        outside_copy.write_bytes(original)
        leaf.unlink()
        leaf.symlink_to(outside_copy)
        with self.assertRaisesRegex(JcodeSetupError, "symlink"):
            verify_jcode_home(self.home, self.pinned)
        leaf.unlink()
        leaf.write_bytes(original)
        # Symlinked intermediate parent directory.
        parent = self.home / "skills/error-handling"
        outside_dir = self.outside / "error-handling"
        shutil.copytree(parent, outside_dir)
        shutil.rmtree(parent)
        parent.symlink_to(outside_dir)
        with self.assertRaisesRegex(JcodeSetupError, "symlink"):
            verify_jcode_home(self.home, self.pinned)
        parent.unlink()
        shutil.copytree(outside_dir, parent)
        # The skills directory itself.
        skills = self.home / "skills"
        outside_skills = self.outside / "skills"
        shutil.copytree(skills, outside_skills)
        shutil.rmtree(skills)
        skills.symlink_to(outside_skills)
        with self.assertRaisesRegex(JcodeSetupError, "symlink"):
            verify_jcode_home(self.home, self.pinned)
        skills.unlink()
        shutil.copytree(outside_skills, skills)
        verify_jcode_home(self.home, self.pinned)
        # Nothing was ever written through a link to the outside.
        self.assertEqual((self.outside / "marker").read_text(), "precious bytes\n")

    def test_install_refuses_to_write_through_symlinked_parents_or_home(self):
        # A symlinked intermediate directory would redirect the copy outside.
        fresh = self.root / "calls" / "c2" / "jcode-home"
        (fresh / "skills").mkdir(parents=True)
        (fresh / "skills" / "error-handling").symlink_to(self.outside / "error-handling")
        with self.assertRaisesRegex(IntegrationError, "symlink"):
            self.integrations.install_jcode_home(fresh, self.manifest)
        self.assertEqual([path.name for path in self.outside.iterdir()], ["marker"])
        self.assertEqual((self.outside / "marker").read_text(), "precious bytes\n")
        # A symlinked home itself is refused before anything is written.
        linked = self.root / "linked-home"
        linked.symlink_to(fresh)
        with self.assertRaisesRegex(IntegrationError, "symlinked jcode home"):
            self.integrations.install_jcode_home(linked, self.manifest)
        # Only a jcode manifest may install into a jcode home.
        pi = self.integrations.prepare(self.repo, self.repo, "implement", [], ["read"],
                                       [self.memory], runtime="pi")
        with self.assertRaisesRegex(IntegrationError, "jcode integration manifest"):
            self.integrations.install_jcode_home(fresh, pi)


class JcodeIntegrationCallTestCase(FolderTestCase):
    """A repository, integration sources (pi_memory removable) and a fake jcode."""

    def setUp(self):
        super().setUp()
        self._inherited_jcode = {key: value for key, value in os.environ.items() if key.startswith("JCODE_")}
        for key in self._inherited_jcode:
            os.environ.pop(key, None)
        fixture_root = self.root / "integration"
        self.fixture_cfg, self.repo, self.memory, _ = integration_fixture(fixture_root)
        patcher = mock.patch.dict(os.environ, {'AGENT_MANAGER_RTK_BIN': str(self.root / 'missing-rtk')})
        patcher.start()
        self.addCleanup(patcher.stop)
        git(self.repo, "init", "-q")
        add_referenced_files(self.fixture_cfg)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        for path in (self.home, self.bin):
            path.mkdir()
        self.fake = self.bin / "jcode"
        self.fake.write_text(FAKE_JCODE)
        self.fake.chmod(0o700)
        self.key_file = self.root / "zai.env"
        self.key_file.write_text(f"ZHIPU_API_KEY='{FAKE_KEY}'\n")
        self.store = Store(self.home / ".runtime")
        self.configure()

    def configure(self, **changes):
        section = {"bin": str(self.fake), "env_file": str(self.key_file), "api_key_env": "ZHIPU_API_KEY",
                   "base_url": "https://api.z.ai/api/coding/paas/v4"}
        options = {"profile": "manager", "pi_bin": str(self.bin / "pi"),
                   "scratch_dir": str(self.root / "scratch"),
                   "integration_mode": "superpowers",
                   "integration_sources": dict(self.fixture_cfg.integration_sources),
                   "memory_dir": str(self.memory),
                   "jcode": section,
                   "worker_runtime": "pi",
                   "worker_resume_delays": []}
        options.update(changes)
        Config(**options).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)

    def drop_pi_memory(self):
        """A jcode-only integration profile: no pi_memory source or memory store."""
        shutil.rmtree(Path(self.cfg.integration_sources["pi_memory"]))
        del self.cfg.integration_sources["pi_memory"]
        self.cfg.memory_dir = None
        self.configure(integration_sources=dict(self.cfg.integration_sources), memory_dir=None)

    def tearDown(self):
        # Detached runners outlive each test: wait for every call this test
        # started to reach a terminal state before the tree is removed.
        import contextlib
        for path in list(self.workers.calls.glob("*/call.json")):
            with contextlib.suppress(Exception):
                self.workers.wait(path.parent.name, 60)
        self.store.db.close()
        os.environ.update(self._inherited_jcode)
        super().tearDown()

    def stage(self, **changes):
        return {"title": "Use the pinned skill", "task": "Follow the assigned skill",
                "acceptance": "The skill was followed", "role": "implement",
                "skills": list(SELECTED), **changes}

    def settled_off(self, call_id, timeout=30):
        """Wait for a terminal state (in a worker sandbox the sandboxed launch
        cannot nest and the call fails after everything was recorded)."""
        status = self.workers.wait(call_id, timeout)
        self.assertNotIn(status["state"], ("starting", "running"), status)
        return status


class JcodeIntegrationStartTests(JcodeIntegrationCallTestCase):
    """Readiness refusals and recorded launch facts: no sandbox nesting needed."""

    def setUp(self):
        super().setUp()
        real = worker_module.subprocess
        self.spawn = mock.Mock(return_value=types.SimpleNamespace(pid=4242))
        class RunnerShim:
            def __getattr__(self, name):
                return getattr(real, name)
        shim = RunnerShim()
        shim.Popen = self.spawn
        patcher = mock.patch.object(worker_module, 'subprocess', shim)
        patcher.start()
        self.addCleanup(patcher.stop)

    def settled_off(self, call_id, timeout=30):
        call_dir, spec, _ = self.workers.read(call_id)
        self.workers.write_status(call_dir, state='finished', after=spec['base'])
        return self.workers.status(call_id)

    def tearDown(self):
        for path in self.workers.calls.glob('*/call.json'):
            self.settled_off(path.parent.name)
        super().tearDown()

    def test_integrated_jcode_start_pins_home_files_and_skills(self):
        self.drop_pi_memory()
        started = self.workers.start(self.repo, self.stage(), tools=["read", "bash"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "jcode")
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(spec["worker_runtime"], "jcode")
        self.assertEqual(spec["integrations"]["worker_runtime"], "jcode")
        self.assertEqual(spec["integrations"]["skills"], SELECTED)
        self.assertEqual(spec["tools"], ["read", "bash"])
        home = Path(spec["jcode"]["home"])
        self.assertEqual(home, self.workers.scratch(started["call_id"]) / "jcode-home")
        actual = {path.relative_to(home).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in sorted(home.rglob("*"))
                  if path.is_file() and path.name != "config.toml"}
        self.assertEqual(actual, spec["jcode"]["home_files"])
        self.assertEqual(set(actual), set(PINNED_SOURCES))
        verify_jcode_home(home, spec["jcode"]["home_files"])

    def test_report_repair_command_and_profile_are_read_only(self):
        # Recovery Task 1, runnable without the outer host: the repair launch
        # keeps only the admitted read/search mappings, resumes the same
        # session id, and its profile drops the repository root while every
        # existing protection stays.
        self.drop_pi_memory()
        started = self.workers.start(self.repo, self.stage(),
                                     tools=["read", "write", "edit", "grep", "find", "ls", "bash"],
                                     runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(self.workers.repair_tools(spec), ["read", "grep", "find", "ls"])
        self.workers.command(spec, call_dir, None)  # the original boundary, recorded beside the repair's
        command = self.workers.command(spec, call_dir, "sess-b4", report_only=True)
        self.assertEqual(command[command.index("--tools") + 1], "read,agentgrep")
        self.assertEqual(command[command.index("--resume") + 1], "sess-b4")
        repair_profile = (call_dir / "report-repair.sb").read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', repair_profile)
        self.assertIn(f'(subpath "{self.workers.scratch(started["call_id"])}")', repair_profile)
        self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', repair_profile)
        self.assertIn(f'(subpath "{self.store.root}")', repair_profile)  # the runtime stays protected
        original_profile = (call_dir / "sandbox.sb").read_text()
        self.assertIn(f'(subpath "{self.repo}")', original_profile)

    def test_tampered_home_refuses_the_next_command(self):
        self.drop_pi_memory()
        started = self.workers.start(self.repo, self.stage(), tools=["read"], runtime="jcode")
        _, spec, _ = self.workers.read(started["call_id"])
        call_dir = self.workers.calls / started["call_id"]
        command = self.workers.command(spec, call_dir, None)
        self.assertEqual(command[1:3], ["-f", str(call_dir / "sandbox.sb")])
        self.assertEqual(command[3], str(self.fake))
        skill = Path(spec["jcode"]["home"]) / "skills/error-handling/SKILL.md"
        original = skill.read_bytes()
        try:
            skill.write_bytes(b"tampered\n")
            with self.assertRaisesRegex(ProviderError, "jcode setup failed"):
                self.workers.command(spec, call_dir, None)
        finally:
            skill.write_bytes(original)
        self.workers.command(spec, call_dir, None)

    def test_jcode_reviewer_maps_read_agentgrep_and_gets_no_repository_root(self):
        self.drop_pi_memory()
        started = self.workers.start(self.repo, self.stage(role="task_review"),
                                     tools=["read", "grep", "find", "ls"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = self.workers.read(started["call_id"])
        self.assertIsNone(spec["integrations"]["memory_dir"])
        self.assertEqual(spec["writable_paths"], [])
        self.assertTrue(spec["cwd"].endswith("review-tree"), spec["cwd"])
        command = self.workers.command(spec, call_dir, None)
        self.assertEqual(command[3:], [str(self.fake), "run", "--ndjson", "--no-update", "-C", spec["cwd"],
                                       "--provider-profile", "zai-harness", "-m", "glm-5.3-flash",
                                       "--tools", "read,agentgrep"])
        profile = (call_dir / "sandbox.sb").read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', profile)
        self.assertNotIn(f'(subpath "{self.memory}")', profile)
        self.assertIn(f'(subpath "{self.workers.scratch(started["call_id"])}")', profile)

    def test_unsupported_selections_never_reach_a_snapshot_or_spawn(self):
        self.drop_pi_memory()
        with mock.patch.object(worker_module.Folder, 'snapshot', side_effect=AssertionError('unexpected snapshot')):
            for tools, needle in ((["read", "remember"], "remember"), (["read", "mcp"], "mcp"),
                                  (["read", "graph_query"], "graph_query")):
                with self.subTest(tools=tools):
                    result = self.workers.start(self.repo, self.stage(), tools=tools, runtime="jcode")
                    self.assertEqual(result["status"], "needs_setup")
                    self.assertIn(needle, result["reason"])
                    self.assertIn("pi runtime", result["reason"])
                    self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])
            result = self.workers.start(self.repo, self.stage(skills=["harness:graphify-query"]),
                                        tools=["read"], runtime="jcode")
            self.assertEqual(result["status"], "needs_setup")
            self.assertIn("graphify-query", result["reason"])
        self.spawn.assert_not_called()
        self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/agent-manager/"), "")

    def test_inherited_pi_memory_variables_never_reach_the_jcode_child(self):
        # Stage 1 item 1: the controller's shell may export the Pi worker's
        # PI_MEMORY_* variables (child_env scrubs only HOST_PREFIXES, so they
        # survive into the launch base). jcode has no memory extension, so the
        # one jcode environment builder must drop them; the integrated launch
        # and the report-repair launch both take their environment from
        # WorkerCalls.attempt, which builds it exactly this way: child_env plus
        # jcode_env (report_only changes the command, never the environment).
        self.drop_pi_memory()
        inherited = {"PI_MEMORY_DIR": str(self.root / "leaked-memory"),
                     "PI_MEMORY_DB": str(self.root / "leaked-memory" / "memory.db"),
                     "PI_MEMORY_CLI": str(self.root / "leaked-memory" / "memory-cli")}
        with mock.patch.dict(os.environ, inherited):
            started = self.workers.start(self.repo, self.stage(), tools=["read", "write", "edit", "grep",
                                                                         "find", "ls", "bash"], runtime="jcode")
            self.assertEqual(started["status"], "started", started)
            call_dir, spec, _ = self.workers.read(started["call_id"])
            base = child_env({"TMPDIR": f"{self.workers.scratch(spec['call_id'])}/",
                              "AGENT_MANAGER_JOB": spec["call_id"],
                              "GIT_CEILING_DIRECTORIES": str(self.workers.scratch_root)})
            for name, value in inherited.items():
                self.assertEqual(base.get(name), value)  # really in the launch base
            env = self.workers.jcode_env(spec, base)
        for name in inherited:
            self.assertNotIn(name, env)
        # The repair launch goes through the same attempt/jcode_env path with
        # only the read-only tool mapping.
        repair = self.workers.command(spec, call_dir, "sess-b4", report_only=True)
        self.assertEqual(repair[repair.index("--tools") + 1], "read,agentgrep")

    def test_cached_integration_cannot_switch_runtimes(self):
        for original, requested in (("jcode", "pi"), ("pi", "jcode")):
            with self.subTest(original=original, requested=requested):
                manifest = self.workers.integrations.prepare(
                    self.repo, self.repo, "implement", SELECTED, ["read"], [self.memory], runtime=original)
                result = self.workers.start(self.repo, self.stage(), tools=["read"], grants=[self.memory],
                                            runtime=requested, integration_manifest=manifest)
                self.assertEqual(result["status"], "needs_setup", result)
                self.assertIn("runtime", result["reason"])
                self.assertIn("fresh call", result["reason"])
                self.assertEqual(list(self.workers.calls.glob("*/call.json")), [])

    def test_missing_pi_memory_source_allows_pi_and_jcode_calls(self):
        self.drop_pi_memory()
        jcode = self.workers.start(self.repo, self.stage(), tools=["read"], runtime="jcode")
        self.assertEqual(jcode["status"], "started", jcode)
        self.settled_off(jcode["call_id"])
        pi = self.workers.start(self.repo, self.stage(), tools=["read"], mode="superpowers")
        self.assertEqual(pi["status"], "started", pi)
        _, spec, _ = self.workers.read(pi["call_id"])
        self.assertIsNone(spec["integrations"]["memory_dir"])
        self.assertNotIn("remember", spec["tools"])
        self.assertNotIn("recall", spec["tools"])
        self.assertNotIn("pi_memory", spec["plugins"])
        self.assertTrue(any("pi_memory" in warning for warning in pi["warnings"]))

    def test_interactive_review_obeys_explicit_runtime_override(self):
        self.drop_pi_memory()
        first = self.workers.start(self.repo, self.stage(), tools=["read", "write"], runtime="jcode")
        self.assertEqual(first["status"], "started", first)
        self.settled_off(first["call_id"])
        specification = self.root / "approved.md"
        specification.write_text("Use the pinned skill\n")
        with mock.patch.object(self.workers, "start", return_value={"status": "started"}) as start:
            explicit = self.workers.review(first["call_id"], specification, final=True,
                                           base_call=first["call_id"], runtime="jcode")
            default = self.workers.review(first["call_id"], specification, base_call=first["call_id"])
        self.assertEqual(explicit["status"], "started")
        self.assertEqual(start.call_args_list[0].kwargs["runtime"], "jcode")
        self.assertIsNone(start.call_args_list[1].kwargs["runtime"])  # profile default (pi)
        self.assertIn("review-packages", explicit["evidence_package"])

    def test_cli_review_forwards_the_explicit_runtime(self):
        specification = self.root / "approved.md"
        specification.write_text("spec\n")
        args = cli.parser().parse_args(["worker", "review", "c1234567890ab", "--spec", str(specification),
                                        "--runtime", "jcode"])
        with mock.patch.object(self.workers, "review", return_value={"status": "started"}) as review, \
                mock.patch("builtins.print"):
            self.assertEqual(cli.worker_command(args, self.workers), 0)
        self.assertEqual(review.call_args.kwargs["runtime"], "jcode")


class JcodeIntegratedRunTests(JcodeIntegrationCallTestCase):
    """The finished integrated jcode run, as the fake child saw it (real Seatbelt)."""

    def setUp(self):
        host_only.skip_unless_outer_host(self, needs_ps=True)
        super().setUp()
        self.drop_pi_memory()

    def started(self, **options):
        options.setdefault("runtime", "jcode")
        options.setdefault("tools", ["read", "write", "edit", "grep", "find", "ls", "bash"])
        result = self.workers.start(self.repo, self.stage(), **options)
        self.assertEqual(result["status"], "started", result)
        status = self.workers.wait(result["call_id"], 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        return result, status

    def seen(self, call_id):
        return json.loads((self.workers.scratch(call_id) / "tmp" / "seen.json").read_text())

    def spec(self, call_id):
        return self.workers.read(call_id)[1]

    def test_integrated_run_carries_pinned_skills_and_overlay_in_the_home(self):
        result, status = self.started()
        call_id = result["call_id"]
        spec = self.spec(call_id)
        seen = self.seen(call_id)
        argv = seen["argv"]
        self.assertEqual(argv[1:4], ["run", "--ndjson", "--no-update"])
        self.assertEqual(argv[argv.index("--tools") + 1], "read,write,edit,agentgrep,bash")
        home_files = seen["home_files"]
        self.assertEqual(home_files["config.toml"], config_toml("https://api.z.ai/api/coding/paas/v4"))
        bundle = Path(spec["integrations"]["bundle"])
        self.assertEqual(home_files["prompt-overlay.md"], (bundle / "prompt-overlay.md").read_text())
        self.assertIn("PONYTAIL MODE ACTIVE", home_files["prompt-overlay.md"])
        self.assertEqual(home_files["skills/error-handling/SKILL.md"],
                         (bundle / "ecc/skills/error-handling/SKILL.md").read_text())
        self.assertEqual(set(home_files), set(spec["jcode"]["home_files"]) | {"config.toml"})
        env = seen["env"]
        self.assertEqual(env["JCODE_HOME"], spec["jcode"]["home"])
        self.assertEqual(env["AGENT_MANAGER_ROLE"], "implement")
        self.assertEqual(env["HARNESS_ZAI_KEY"], FAKE_KEY)
        for name in ("PI_MEMORY_DIR", "PI_MEMORY_DB", "PI_MEMORY_CLI"):
            self.assertNotIn(name, env)
        prompt = (self.workers.calls / call_id / "prompt.txt").read_text()
        self.assertIn("Worker runtime: jcode", prompt)
        self.assertIn("agentgrep", prompt)
        self.assertIn("Read and follow each assigned skill", prompt)
        self.assertNotIn("PI_MEMORY", prompt)
        self.assertTrue(status["complete"])
        report = json.loads(status["report"])
        self.assertEqual((report["report_version"], report["role"]), ("2", "implement"))
        self.assertEqual(self.store.meta("quota_zai", {}).get("source"), "jcode_folder_worker")

    def test_integrated_reviewer_runs_read_only_on_the_exported_tree(self):
        result, _ = self.started(tools=["read", "grep", "find", "ls"])
        specification = self.root / "approved.md"
        specification.write_text("Use the pinned skill; no Git publication\n")
        reviewed = self.workers.review(result["call_id"], specification, base_call=result["call_id"],
                                       runtime="jcode")
        self.assertEqual(reviewed["status"], "started", reviewed)
        status = self.workers.wait(reviewed["call_id"], 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        report = json.loads(status["report"])
        self.assertEqual(report["role"], "task_review")
        spec = self.spec(reviewed["call_id"])
        seen = self.seen(reviewed["call_id"])
        self.assertEqual(seen["cwd"], spec["cwd"])
        self.assertTrue(Path(spec["cwd"]).is_relative_to(
            self.workers.calls / reviewed["call_id"] / "review-tree"))
        self.assertEqual(seen["env"]["AGENT_MANAGER_ROLE"], "task_review")
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "read,agentgrep")
        prompt = (self.workers.calls / reviewed["call_id"] / "prompt.txt").read_text()
        self.assertIn("independent reviewer", prompt)
        self.assertNotIn("PI_MEMORY", prompt)

    def test_jcode_report_repair_is_read_only_and_enforced(self):
        # Recovery Task 1 on the optional runtime: a malformed jcode report gets
        # one same-session repair with only the read/search tool mapping, its
        # scratch-held home and session, and no repository write access.
        (self.bin / "jcode-report-mode").write_text("malformed-first")
        result, status = self.started()
        call_id = result["call_id"]
        self.assertEqual(status["state"], "finished", status.get("failure"))
        repair = status["report_repair"]
        self.assertTrue(repair["attempted"])
        self.assertTrue(repair["succeeded"], repair)
        self.assertEqual(repair["before_tree"], repair["after_tree"])
        call_dir = self.workers.calls / call_id
        self.assertIn("final report follows", (call_dir / "report-attempt-0.txt").read_text())
        self.assertEqual(json.loads((call_dir / "report-attempt-1.txt").read_text())["role"], "implement")
        self.assertEqual(json.loads(status["report"])["status"], "done")
        attempts = json.loads((self.workers.scratch(call_id) / "tmp" / "repair-attempts.json").read_text())
        self.assertIn("denied", attempts["source"], attempts)
        self.assertFalse((self.repo / "repair-write.txt").exists())
        self.assertNotIn("repair-write.txt", status["changed"])
        command = status["repair_command"]
        self.assertEqual(command[command.index("--tools") + 1], "read,agentgrep")
        self.assertEqual(command[command.index("--resume") + 1], "sess-b4")
        self.assertIn("could not read your final report",
                      (call_dir / "report-repair-prompt.txt").read_text())
        repair_profile = (call_dir / "report-repair.sb").read_text()
        self.assertNotIn(f'(subpath "{self.repo}")', repair_profile)
        self.assertIn(f'(subpath "{self.workers.scratch(call_id)}")', repair_profile)
        self.assertIn(f'(subpath "{self.repo / ".git" / "hooks"}")', repair_profile)
        # The optional runtime stays free of Pi-only tools, memory and MCP.
        self.assertNotIn("remember", command[command.index("--tools") + 1])
        for name in ("PI_MEMORY_DIR", "PI_MEMORY_DB", "PI_MEMORY_CLI"):
            self.assertNotIn(name, self.seen(call_id)["env"])

    def test_integrated_resume_keeps_runtime_and_repins_the_home(self):
        first, _ = self.started(tools=["read"])
        resumed = self.workers.resume(first["call_id"], "Verify again")
        self.assertEqual(resumed["status"], "started", resumed)
        self.assertEqual(resumed["runtime"], "jcode")
        status = self.workers.wait(resumed["call_id"], 60)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        spec = self.spec(resumed["call_id"])
        first_spec = json.loads((self.workers.calls / first["call_id"] / "call.json").read_text())
        self.assertEqual(spec["worker_runtime"], "jcode")
        self.assertEqual(spec["integrations"]["bundle"], first_spec["integrations"]["bundle"])
        self.assertEqual(spec["jcode"]["home_files"], first_spec["jcode"]["home_files"])
        argv = self.seen(resumed["call_id"])["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-b4")
        verify_jcode_home(Path(spec["jcode"]["home"]), spec["jcode"]["home_files"])


class HeadlessWorkerRuntimeTests(legacy.HarnessTestCase):
    """The headless stage field: explicit runtime, legacy default, validation."""

    def test_explicit_stage_runtime_reaches_the_worker_and_survives_revision(self):
        self.providers.plan = {"stages": [{**legacy.STAGE, "worker_runtime": "jcode"}],
                               "permission_requests": []}
        self.providers.reviews = [legacy.review(verdict="revise", feedback="Tighten the check"),
                                  legacy.review()]
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual([call["runtime"] for call in self.workers.started], ["jcode", "jcode"])
        self.assertEqual(self.store.get(job["id"])["stages"][0]["worker_runtime"], "jcode")

    def test_fresh_decisions_default_the_runtime_to_pi(self):
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "completed")
        self.assertEqual([call["runtime"] for call in self.workers.started], ["pi"])

    def test_saved_plan_without_runtime_keeps_the_profile_default(self):
        stage = {key: value for key, value in legacy.STAGE.items() if key != "worker_runtime"}
        job = self.engine.add("Create greeting", self.repo, plan=[stage])
        result = self.finish(job)
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(self.workers.started[0]["runtime"])
        self.assertNotIn("worker_runtime", self.store.get(result["id"])["stages"][0])

    def test_invalid_stage_runtime_never_dispatches(self):
        self.providers.plan = {"stages": [{**legacy.STAGE, "worker_runtime": "codex"}],
                               "permission_requests": []}
        job = self.finish(self.submit())
        self.assertEqual(job["status"], "paused_error")
        self.assertEqual(self.workers.started, [])

    def test_worker_runtime_needs_setup_holds_configuration(self):
        def refusing(folder, stage, tools=None, *args, **kwargs):
            return {"status": "needs_setup", "reason": "jcode binary not found: jcode",
                    "next": "Install jcode 0.99.1"}
        with mock.patch.object(self.workers, "start", side_effect=refusing):
            job = self.engine.add("Create greeting", self.repo)
            result = self.finish(job)
        self.assertEqual(result["status"], "paused_config")
        self.assertIn("jcode binary not found", result["pause_reason"])
        self.assertIn("Install jcode 0.99.1", result["pause_reason"])

    def test_manager_decisions_describe_the_worker_runtimes(self):
        self.submit()
        self.engine.wake()
        manager = self.providers.managers()[0]
        self.assertIn("worker_runtime", manager["prompt"])
        payload = json.loads(manager["prompt"].split("INPUT DATA:\n", 1)[1])
        self.assertEqual(payload["worker"]["default_runtime"], "pi")
        self.assertEqual(payload["worker"]["runtimes"]["pi"]["model"], "glm-5.3")
        self.assertEqual(payload["worker"]["runtimes"]["jcode"],
                         {"model": "glm-5.3-flash", "effort": "max"})


if __name__ == "__main__":
    unittest.main()
