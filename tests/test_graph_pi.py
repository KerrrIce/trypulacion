"""Selected Pi worker graph access (stage 4).

Covers the worker half of docs/plans/GRAPHIFY_INTEGRATION_PLAN.md stage 4:
the harness-owned ``harness:graphify-query`` skill appears in the worker
catalogue only while the profile's graphify section is enabled (never for the
manager), selecting it pins the skill, the query helper with its lib copy, the
exact agent_harness modules the helper imports and one Pi extension leaf into
the integration bundle, admits exactly one ``graph_query`` tool (reviewers
keep their read-only surface plus that tool), and the worker binds the call's
graph to its exact base snapshot before launch — a selected call whose graph
cannot be prepared never launches. Unselected and legacy bundles keep exactly
their previous bytes, ids, flags and environment.

Fake-provider worker tests follow tests/test_integrated_worker.py; one real
installed-Pi loader probe (tests/fixtures/pi_graph_probe.mjs) loads a selected
manifest with DefaultResourceLoader and executes the real graph_query tool
against a real tiny fixture binding under Seatbelt, once per interpreter from
``GRAPHIFY_TEST_PYTHONS`` (default: the configured interpreter) — see
``tests/graphify_versions.py``. The real-Pi and worker tests need the outer
host (nested Seatbelt and ps are denied inside a controller sandbox); they
skip through ``tests/host_only.py`` with reasons starting OUTER-HOST-ONLY:,
so run the suite outside any sandbox to execute them.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

# The sibling test modules (integration fixtures, graph fixtures) are plain
# top-level modules, importable however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import graphify_versions
import host_only
import test_graph_query as graph_tests
from agent_harness.folder import Folder
from agent_harness.graph import GraphStore, GraphifySettings
from agent_harness.graph_adapter import ExtractionError
from agent_harness.integrations import (
    GRAPH_BUNDLE_EXTENSION,
    GRAPH_BUNDLE_HELPER,
    GRAPH_BUNDLE_SKILL,
    GRAPH_PINNED_MODULES,
    HARNESS_SKILL,
    ROLES,
    IntegrationError,
    Integrations,
)
from agent_harness.output_filters import worker_launch_env
from agent_harness.sandbox import SANDBOX_EXEC, pi_protected_paths, seatbelt_profile
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_integrations import integration_fixture
from test_worker import git

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-pi"
FAKE_TOOLCHAIN = graph_tests.FAKE_TOOLCHAIN
PI_MEMORY_SOURCE = (Path.home() / 'Harness/GhClonedTools/pi-memory')
PONYTAIL_SOURCE = (Path.home() / 'Harness/GhClonedTools/ponytail')
HAVE_SEATBELT = Path(SANDBOX_EXEC).is_file()
GRAPH_PINNED_KEYS = (GRAPH_BUNDLE_SKILL, GRAPH_BUNDLE_EXTENSION, GRAPH_BUNDLE_HELPER,
                     *(f"graphify/lib/agent_harness/{module}" for module in GRAPH_PINNED_MODULES))


def require_worker_runtime(test):
    """The detached runner needs a real nested Seatbelt profile and ps; both
    are denied inside a controller sandbox, so skip unless on the outer host
    (AM-010) with the shared OUTER-HOST-ONLY marker."""
    host_only.skip_unless_outer_host(test, needs_ps=True,
                                     why="the detached worker runner needs real sandbox-exec and ps")


def env_for_children(extra=None):
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CEILING_DIRECTORIES": str(TMP), **(extra or {})}


# --------------------------------------------------------------------------
# Catalogue and admission
# --------------------------------------------------------------------------


class GraphPiCase(unittest.TestCase):
    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.dir)
        self.cfg.scratch_dir = str(self.dir / "scratch")
        self.runtime = self.dir / "runtime"
        self.integrations = Integrations(self.cfg, self.runtime)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def enable(self, python=sys.executable):
        self.cfg.graphify = {"enabled": True, "python": python}

    def prepare(self, **changes):
        options = {"folder": self.repo, "repository": self.repo, "role": "implement",
                   "skills": [], "tools": ["bash"], "grants": [self.memory]}
        options.update(changes)
        return self.integrations.prepare(**options)


class CatalogueTests(GraphPiCase):
    def test_disabled_graphify_hides_and_refuses_explicit_selection(self):
        for role in (*ROLES, "manager"):
            entries, _, _ = self.integrations.task_catalogue(self.repo, self.repo, role)
            self.assertNotIn(HARNESS_SKILL, [entry["id"] for entry in entries], role)
        with self.assertRaisesRegex(IntegrationError, "graphify-query"):
            self.prepare(skills=[HARNESS_SKILL])
        with self.assertRaisesRegex(IntegrationError, "graph_query"):
            self.prepare(tools=["bash", "graph_query"])
        # The worker tool check admits it only for integrated calls.
        from agent_harness.worker import check_tools
        with self.assertRaises(ValueError):
            check_tools(["read", "graph_query"])
        self.assertEqual(check_tools(["read", "graph_query"], True), ["read", "graph_query"])

    def test_enabled_catalogue_offers_the_skill_to_workers_only(self):
        self.enable()
        for role in ROLES:
            entries, _, _ = self.integrations.task_catalogue(self.repo, self.repo, role)
            self.assertIn(HARNESS_SKILL, [entry["id"] for entry in entries], role)
        entries, _, _ = self.integrations.task_catalogue(self.repo, self.repo, "manager")
        self.assertNotIn(HARNESS_SKILL, [entry["id"] for entry in entries])
        entry = next(e for e in self.integrations.task_catalogue(self.repo, self.repo, "verify")[0]
                     if e["id"] == HARNESS_SKILL)
        self.assertEqual(entry["name"], "graphify-query")
        self.assertTrue(entry["description"])
        manifest = self.prepare(skills=[HARNESS_SKILL])
        self.assertEqual(manifest["skills"], [HARNESS_SKILL])

    def test_selection_does_not_change_other_admission(self):
        baseline = self.prepare(skills=["ecc:error-handling"])  # graphify still disabled
        self.enable()
        selected = self.prepare(skills=["ecc:error-handling", HARNESS_SKILL])
        self.assertEqual(selected["available_skills"],
                         [*baseline["available_skills"], HARNESS_SKILL])
        self.assertEqual(selected["skills"], ["ecc:error-handling", HARNESS_SKILL])
        self.assertEqual(len(selected["skill_paths"]), 2)

    def test_every_bundled_module_imports_only_bundled_modules(self):
        # Item 8b review A1: the pinned bundle carries exactly
        # GRAPH_PINNED_MODULES, and folder.py grew a `from .config import …`
        # that the bundle does not carry — the worker's graph tool died with
        # ModuleNotFoundError: No module named 'agent_harness.config'. Every
        # agent_harness import of a bundled module must name another bundled
        # module (graph.py's sandbox import included; sandbox and folder stay
        # stdlib-only), relatively, never absolutely.
        import agent_harness
        package = Path(agent_harness.__file__).resolve().parent
        bundled = {Path(module).name for module in GRAPH_PINNED_MODULES}
        for module in GRAPH_PINNED_MODULES:
            source = (package / module).read_text(encoding="utf-8")
            for name in re.findall(r"^from \.([A-Za-z_][\w]*) import", source, re.MULTILINE):
                self.assertIn(f"{name}.py", bundled | {"__init__.py"},
                              f"{module} imports .{name}, which the graph bundle does not carry "
                              "(GRAPH_PINNED_MODULES); the worker's graph tool would die with "
                              "ModuleNotFoundError")
            for name in re.findall(r"^from \. import ([\w, ]+)", source, re.MULTILINE):
                for one in [part.strip() for part in name.split(",")]:
                    self.assertIn(f"{one}.py", bundled | {"__init__.py"},
                                  f"{module} imports .{one}, which the graph bundle does not carry")
            self.assertEqual(re.findall(r"^\s*from agent_harness\.[\w.]+ import", source,
                                        re.MULTILINE), [],
                             f"{module} must import siblings relatively, not absolutely")


class SelectedManifestTests(GraphPiCase):
    def test_selected_manifest_pins_graph_resources_and_admits_one_tool(self):
        self.enable()
        manifest = self.prepare(skills=[HARNESS_SKILL], tools=["bash"])
        bundle = Path(manifest["bundle"])
        self.assertEqual(manifest["tools"].count("graph_query"), 1)
        self.assertEqual(manifest["tools"][-1], "graph_query")
        leaf = str(bundle / GRAPH_BUNDLE_EXTENSION)
        self.assertIn(leaf, manifest["native_extensions"])
        self.assertEqual([flag for flag in manifest["worker_flags"] if flag == leaf], [leaf])
        self.assertEqual([manifest["worker_flags"][index - 1]
                          for index, flag in enumerate(manifest["worker_flags"])
                          if flag == leaf and index > 0], ["-e"])
        self.assertEqual(manifest["environment"]["AGENT_MANAGER_GRAPH_HELPER"], str(bundle / GRAPH_BUNDLE_HELPER))
        self.assertEqual(manifest["environment"]["AGENT_MANAGER_GRAPH_PYTHON"], sys.executable)
        for key in GRAPH_PINNED_KEYS:
            self.assertTrue((bundle / key).is_file(), key)
            self.assertIn(key, manifest["hashes"])
        self.assertIn(GRAPH_BUNDLE_HELPER, manifest["executables"])
        self.assertNotIn(GRAPH_BUNDLE_SKILL, manifest["executables"])
        # The pinned bytes are exactly the current harness resources and modules.
        package = ROOT / "agent_harness"
        for key, source in {GRAPH_BUNDLE_SKILL: ROOT / "agent_harness/resources/skills/graphify-query/SKILL.md",
                            GRAPH_BUNDLE_EXTENSION: ROOT / "agent_harness/resources/graphify_query_extension.ts",
                            GRAPH_BUNDLE_HELPER: ROOT / "agent_harness/resources/graph_query_helper.py",
                            **{f"graphify/lib/agent_harness/{module}": package / module
                               for module in GRAPH_PINNED_MODULES}}.items():
            self.assertEqual((bundle / key).read_bytes(), Path(source).read_bytes(), key)
        self.integrations.verify(manifest)
        # The skill travels through the existing --skill mechanism.
        self.assertEqual(manifest["skill_paths"], [str(bundle / "harness/skills/graphify-query")])
        # The pinned helper runs from the bundle's own lib copy, from any cwd,
        # with no checkout agent_harness importable anywhere else.
        unrelated = self.dir / "unrelated"
        unrelated.mkdir()
        run = subprocess.run([sys.executable, str(bundle / GRAPH_BUNDLE_HELPER),
                              "--binding", str(self.dir / "missing-binding.json"),
                              "--question", "helper"],
                             capture_output=True, text=True, cwd=str(unrelated),
                             env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
                                  "GIT_CEILING_DIRECTORIES": str(TMP)}, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["status"], "invalid_binding")

    def test_unselected_manifest_bytes_flags_and_environment_are_unchanged(self):
        disabled = self.prepare(skills=["ecc:error-handling"])
        self.enable()
        enabled = self.prepare(skills=["ecc:error-handling"])
        self.assertEqual(enabled["bundle"], disabled["bundle"])
        self.assertEqual(enabled["hashes"], disabled["hashes"])
        self.assertEqual(enabled["executables"], disabled["executables"])
        self.assertNotIn("graph_query", enabled["tools"])
        for key in enabled["hashes"]:
            self.assertFalse(key.startswith("graphify/") or key.startswith("harness/"), key)
        self.assertFalse(any(key.startswith("AGENT_MANAGER_GRAPH_") for key in enabled["environment"]))
        self.assertFalse(any(str(Path(enabled["bundle"]) / part) in enabled["worker_flags"]
                             for part in (GRAPH_BUNDLE_EXTENSION, GRAPH_BUNDLE_HELPER)))
        self.integrations.verify(enabled)

    def test_explicit_graph_query_without_the_skill_is_refused(self):
        self.enable()
        with self.assertRaisesRegex(IntegrationError, "Unsupported worker tool"):
            self.prepare(tools=["read", "graph_query"])
        with self.assertRaisesRegex(IntegrationError, "Unsupported worker tool"):
            self.prepare(role="task_review", tools=["read", "graph_query"])

    def test_review_role_keeps_readonly_tools_plus_graph_query(self):
        self.enable()
        manifest = self.prepare(role="final_review", skills=[HARNESS_SKILL], tools=["read"])
        self.assertEqual(manifest["tools"], ["read", "remember", "recall", "graph_query"])
        for denied in ("bash", "write", "edit", "mcp"):
            self.assertNotIn(denied, manifest["tools"])
        # The reviewer still gets the pinned leaf so the tool can register.
        self.assertIn("AGENT_MANAGER_GRAPH_HELPER", manifest["environment"])
        leaf = str(Path(manifest["bundle"]) / GRAPH_BUNDLE_EXTENSION)
        self.assertIn(leaf, manifest["native_extensions"])
        self.integrations.verify(manifest)


# --------------------------------------------------------------------------
# Fake-provider integrated worker calls
# --------------------------------------------------------------------------

FAKE_PI = '''#!/usr/bin/env python3.14
import json,os,sys
prompt=sys.stdin.read()
if '--session-dir' in sys.argv:
    session_dir=sys.argv[sys.argv.index('--session-dir')+1]
    os.makedirs(session_dir,exist_ok=True)
    open(os.path.join(session_dir,'conversation.jsonl'),'w').write('{}\\n')
with open(os.path.join(os.environ['TMPDIR'],'seen.json'),'w') as seen:
    json.dump({'argv':sys.argv,'env':dict(os.environ),'prompt':prompt},seen)
role=os.environ.get('AGENT_MANAGER_ROLE','implement')
open(os.path.join(os.environ['PI_MEMORY_DIR'],'exposure'),'a').write('used\\n')
print('AGENT_MANAGER_MEMORY_READY',file=sys.stderr)
report={'report_version':'2','role':role,'summary':'checked','complete':True,'status':'done',
        'questions':[],'risks':'','checks':[{'command':'inspect','passed':True,'evidence':'ok'}]}
if role in ('task_review','final_review'):
    report.update(spec_verdict='pass',quality_verdict='pass',findings=[],reviewed_base='base',reviewed_head='head')
print(json.dumps({'type':'agent_end','willRetry':False,'messages':[{'role':'assistant','provider':'zai',
      'model':'glm-5.3','stopReason':'stop','content':[{'type':'text','text':json.dumps(report)}]}]}))
'''


class WorkerGraphCase(unittest.TestCase):
    """Integrated calls with a fake Pi and a fake graph builder."""

    def setUp(self):
        require_worker_runtime(self)
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.dir)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "core.py").write_text(graph_tests.CORE_PY, encoding="utf-8")
        (self.repo / "tools").mkdir()
        (self.repo / "tools" / "cli.py").write_text(graph_tests.CLI_PY, encoding="utf-8")
        git(self.repo, "add", "lib", "tools")
        git(self.repo, "commit", "-qm", "fixture code")
        self.cfg.graphify = {"enabled": True, "python": sys.executable}
        self.home = self.dir / "home"
        self.home.mkdir()
        self.fake = self.dir / "pi"
        self.fake.write_text(FAKE_PI)
        self.fake.chmod(0o700)
        self.cfg.pi_bin = str(self.fake)
        self.cfg.scratch_dir = str(self.dir / "scratch")
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.fail_build = None
        self.graphs = GraphStore(self.store.root, GraphifySettings(enabled=True, python=sys.executable),
                                 toolchain=dict(FAKE_TOOLCHAIN), builder=self.builder)
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.workers.graph_store = lambda: self.graphs
        self.stage = {"title": "graph work", "task": "use the graph", "acceptance": "done",
                      "skills": [HARNESS_SKILL], "role": "implement"}

    def tearDown(self):
        self.store.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    builds = 0  # real builds the fake builder ran (reuse tests compare it)

    def builder(self, source, out_dir):
        if self.fail_build is not None:
            raise self.fail_build
        self.builds += 1
        return graph_tests.write_fake_build(graph_tests.fake_graph(Path(source)), Path(out_dir))

    def start(self, **kwargs):
        options = {"folder": self.repo, "stage": self.stage, "tools": ["read", "bash"],
                   "grants": [self.memory]}
        options.update(kwargs)
        result = self.workers.start(**options)
        self.assertEqual(result["status"], "started", result)
        status = self.workers.wait(result["call_id"], 20)
        self.assertEqual(status["state"], "finished", status)
        return result, status

    def seen(self, call_id):
        return json.loads((self.workers.scratch(call_id) / "seen.json").read_text())

    def test_selected_call_binds_its_base_snapshot_before_launch(self):
        result, status = self.start()
        _, spec, _ = self.workers.read(result["call_id"])
        graph = spec["graph"]
        self.assertEqual(set(graph), {"binding", "graph_id", "snapshot", "tree", "scope",
                                      "corpus_digest", "context", "reused"})
        self.assertEqual(graph["snapshot"], spec["base"])
        self.assertEqual(graph["context"], "working_tree")
        self.assertEqual(graph["scope"], ".")
        document = json.loads(Path(graph["binding"]).read_text())
        self.assertEqual(document["snapshot"], spec["base"])
        self.assertEqual(document["context"], "working_tree")
        self.assertEqual(document["graph_id"], graph["graph_id"])
        self.assertTrue(Path(document["artifact"]).is_dir())
        seen = self.seen(result["call_id"])
        argv, env = seen["argv"], seen["env"]
        self.assertEqual(argv[argv.index("--tools") + 1].split(",").count("graph_query"), 1)
        leaf = str(Path(spec["integrations"]["bundle"]) / GRAPH_BUNDLE_EXTENSION)
        self.assertEqual([flag for flag in argv if flag == leaf], [leaf])
        self.assertEqual([argv[index - 1] for index, flag in enumerate(argv) if flag == leaf], ["-e"])
        self.assertEqual(env["AGENT_MANAGER_GRAPH_BINDING"], graph["binding"])
        self.assertEqual(env["AGENT_MANAGER_GRAPH_HELPER"],
                         spec["integrations"]["environment"]["AGENT_MANAGER_GRAPH_HELPER"])
        self.assertEqual(env["AGENT_MANAGER_GRAPH_WORKING_ROOT"], spec["folder"])
        # The binding lives with the controller's published graphs.
        self.assertTrue(Path(graph["binding"]).resolve().is_relative_to(self.store.root / "graphs" / "bindings"))

    def test_unselected_call_gets_no_graph_tool_binding_or_flags(self):
        result, status = self.start(stage={**self.stage, "skills": ["ecc:error-handling"]})
        _, spec, _ = self.workers.read(result["call_id"])
        self.assertNotIn("graph", spec)
        self.assertNotIn("graph_query", spec["tools"])
        seen = self.seen(result["call_id"])
        argv, env = seen["argv"], seen["env"]
        self.assertNotIn("graph_query", argv[argv.index("--tools") + 1])
        self.assertNotIn(GRAPH_BUNDLE_EXTENSION, " ".join(argv))
        for name in ("AGENT_MANAGER_GRAPH_BINDING", "AGENT_MANAGER_GRAPH_HELPER",
                     "AGENT_MANAGER_GRAPH_PYTHON", "AGENT_MANAGER_GRAPH_WORKING_ROOT"):
            self.assertNotIn(name, env)
        self.assertNotIn("graphify-query", seen["prompt"])
        self.assertNotIn("graph_query", seen["prompt"])

    def test_selected_review_call_binds_an_immutable_export(self):
        result, status = self.start(stage={**self.stage, "role": "final_review"}, tools=["read"])
        _, spec, _ = self.workers.read(result["call_id"])
        self.assertEqual(spec["graph"]["context"], "immutable_export")
        self.assertEqual(spec["tools"], ["read", "remember", "recall", "graph_query"])
        self.assertTrue(spec["cwd"].endswith("review-tree"))
        seen = self.seen(result["call_id"])
        self.assertEqual(seen["env"]["AGENT_MANAGER_GRAPH_BINDING"], spec["graph"]["binding"])
        self.assertNotIn("AGENT_MANAGER_GRAPH_WORKING_ROOT", seen["env"])

    def test_unchanged_resume_keeps_the_selection_and_pins_the_original_binding(self):
        first, _ = self.start()
        # The checkout drifts after the first call ended: an unchanged resume
        # still keeps the original binding document (stage 5); the query tool
        # discloses the drift as stale_for_working_tree at query time.
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef drifted():\n    return 3\n", encoding="utf-8")
        resumed = self.workers.resume(first["call_id"], "Check again with the graph")
        self.assertEqual(resumed["status"], "started", resumed)
        status = self.workers.wait(resumed["call_id"], 20)
        self.assertEqual(status["state"], "finished", status)
        _, spec, _ = self.workers.read(resumed["call_id"])
        _, original, _ = self.workers.read(first["call_id"])
        self.assertIn(HARNESS_SKILL, spec["integrations"]["skills"])
        self.assertEqual(spec["integrations"], original["integrations"])
        self.assertIn("graph_query", spec["tools"])
        # The pinned binding is the original one, bound to the original
        # snapshot — even though the resumed call's own base is newer.
        self.assertEqual(spec["graph"], {**original["graph"], "reused": True})
        self.assertEqual(spec["graph"]["snapshot"], original["graph"]["snapshot"])
        self.assertNotEqual(spec["graph"]["snapshot"], spec["base"])
        self.assertEqual(self.seen(resumed["call_id"])["env"]["AGENT_MANAGER_GRAPH_BINDING"],
                         spec["graph"]["binding"])
        self.assertIn("--fork", status["command"])

    def test_selected_call_without_a_preparable_graph_runs_without_it(self):
        from unittest import mock
        from types import SimpleNamespace
        from agent_harness import worker as worker_module
        self.fail_build = ExtractionError("graphify extract failed (exit 1): boom")
        real = worker_module.subprocess
        fake = SimpleNamespace(Popen=mock.Mock(return_value=SimpleNamespace(pid=4242)),
                               run=real.run, DEVNULL=real.DEVNULL, STDOUT=real.STDOUT)
        with mock.patch.object(worker_module, "subprocess", fake):
            result = self.workers.start(self.repo, self.stage, tools=["read"], grants=[self.memory])
        self.assertEqual(result["status"], "started")
        self.assertTrue(any("build_failed" in warning for warning in result["warnings"]))
        _, spec, _ = self.workers.read(result["call_id"])
        self.assertEqual(spec["graph_unavailable"]["status"], "build_failed")
        self.assertNotIn("graph_query", spec["tools"])
        self.assertNotIn(HARNESS_SKILL, spec["integrations"]["skills"])
        self.assertEqual(self.graphs.published_artifacts(), [])


# --------------------------------------------------------------------------
# Real installed Pi loader probe under Seatbelt
# --------------------------------------------------------------------------


class StageBindingDispatchTests(WorkerGraphCase):
    """Task 7b dispatch distribution, through the real runner (the in-sandbox
    unit coverage lives in tests/test_graph_review.py's WorkerPinCase world;
    this one proves the same reuse end to end on the outer host)."""

    def test_a_selected_call_reuses_the_accepted_stage_binding(self):
        from agent_harness import graph as graph_module
        from agent_harness.context import ContextStore
        from agent_harness.graph import read_stage_bindings, repository_identity
        from agent_harness.maintenance import (MaintenanceQueue,
                                               UnavailableMemoryAdapter)
        from test_maintenance import FakeExecutor
        contexts = ContextStore(self.store)
        folder = Folder(self.repo)
        identity = {"host": "claude", "host_session_id": "hs-refresh",
                    "repository_id": repository_identity(folder),
                    "worktree": str(folder.root), "branch": "main",
                    "head": git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"],
                              {"kind": "worker_call_started", "event_id": "e1",
                               "payload": {}})
        commit = git(self.repo, "rev-parse", "HEAD")
        bridges = self.dir / "bridges"
        bridges.mkdir(exist_ok=True)
        queue = MaintenanceQueue(
            self.cfg, self.store, executor=FakeExecutor(),
            adapter=UnavailableMemoryAdapter(), bridge_dir=str(bridges),
            graph_store_factory=lambda task: self.graphs)
        task = queue.enqueue_stage(session["session_id"], "job-1:1", commit, 1)
        self.assertEqual(queue.run(task["task_id"])["state"], "done")
        stage_binding = read_stage_bindings(self.store.root)[0]
        (self.repo / ".dev-repo.json").unlink(missing_ok=True)
        builds_before = self.builds
        result, status = self.start()
        _, spec, _ = self.workers.read(result["call_id"])
        graph = spec["graph"]
        self.assertTrue(graph["reused"])
        self.assertEqual(graph["binding"], stage_binding["binding"])
        self.assertEqual(graph["snapshot"], commit)
        self.assertNotEqual(graph["snapshot"], spec["base"])
        self.assertEqual(Folder(self.repo).tree(spec["base"]), stage_binding["tree"])
        self.assertEqual(self.builds, builds_before)
        self.assertEqual(self.seen(result["call_id"])["env"]["AGENT_MANAGER_GRAPH_BINDING"],
                         stage_binding["binding"])


class RealPiGraphProbeTestsMixin:
    """The real Pi loader registers exactly one graph_query tool and the real
    helper answers a bounded query, all read-only under Seatbelt.

    Generated once per interpreter (``RealPiGraphProbeTests_*``); the class
    name carries the graphifyy version that built the probed graph.
    """

    @classmethod
    def setUpClass(cls):
        pi, node = shutil.which("pi"), shutil.which("node")
        if not pi or not node:
            raise unittest.SkipTest("Requires the installed Pi and node")
        # The package directory comes from the one resolver (both layouts,
        # s5-pi-managed-install): PATH's `pi` may be the self-managed
        # launcher, whose parents are ~/.pi, not the package.
        from agent_harness.providers import PiPackageError, resolve_pi_package
        try:
            resolved = resolve_pi_package(pi)
        except PiPackageError as exc:
            raise unittest.SkipTest(f"Installed Pi is not resolvable: {exc}")
        cls.pi_runtime = Path(resolved["package_dir"])
        cls.node = node
        if not (cls.pi_runtime / "dist/core/resource-loader.js").exists():
            raise unittest.SkipTest("Installed Pi does not expose its resource loader")
        if not (PI_MEMORY_SOURCE / "extensions/pi-memory/index.ts").is_file() \
                or not (PONYTAIL_SOURCE / "pi-extension/index.js").is_file():
            raise unittest.SkipTest("Requires the supplied pi-memory and Ponytail sources")
        if not cls.GRAPHIFY_PYTHON or not Path(cls.GRAPHIFY_PYTHON).is_file():
            raise unittest.SkipTest(
                f"Graphify interpreter not found: {cls.GRAPHIFY_PYTHON}")
        if not HAVE_SEATBELT:
            raise unittest.SkipTest("Requires macOS Seatbelt")
        host_only.skip_unless_outer_host(
            cls, why="the real Pi loader probe runs under a real sandbox-exec profile")
        suffix = (cls.GRAPHIFY_VERSION or "unknown").replace(".", "-")
        cls.dir = TMP / f"pi-graph-probe-{suffix}"
        shutil.rmtree(cls.dir, ignore_errors=True)
        cls.dir.mkdir(parents=True)
        cls.cfg, cls.repo, cls.memory, _ = integration_fixture(cls.dir)
        cls.cfg.integration_sources["pi_memory"] = str(PI_MEMORY_SOURCE)
        cls.cfg.integration_sources["ponytail"] = str(PONYTAIL_SOURCE)
        project = json.loads((cls.repo / ".dev-repo.json").read_text())
        project["worker"]["append_system_prompt"] = [str(PONYTAIL_SOURCE / "skills/ponytail/SKILL.md")]
        (cls.repo / ".dev-repo.json").write_text(json.dumps(project))
        git(cls.repo, "init", "-q", "-b", "main")
        git(cls.repo, "config", "user.name", "Test")
        git(cls.repo, "config", "user.email", "test@example.invalid")
        (cls.repo / "lib").mkdir()
        (cls.repo / "lib" / "core.py").write_text(graph_tests.CORE_PY, encoding="utf-8")
        (cls.repo / "tools").mkdir()
        (cls.repo / "tools" / "cli.py").write_text(graph_tests.CLI_PY, encoding="utf-8")
        git(cls.repo, "add", "lib", "tools")
        git(cls.repo, "commit", "-qm", "fixture code")
        cls.cfg.graphify = {"enabled": True, "python": cls.GRAPHIFY_PYTHON}
        cls.runtime = cls.dir / "runtime"
        cls.graphs = GraphStore(cls.runtime,
                                GraphifySettings(enabled=True, python=cls.GRAPHIFY_PYTHON))
        cls.result = cls.graphs.prepare(Folder(cls.repo))
        assert cls.result["status"] == "ready", cls.result
        cls.artifact = Path(cls.result["artifact"])
        cls.bindings = {"working_tree": cls.graphs.write_binding(cls.result),
                        "immutable_export": cls.graphs.write_binding(cls.result, context="immutable_export")}
        cls.integrations = Integrations(cls.cfg, cls.runtime)
        cls.manifests = {}
        for role in ("implement", "final_review"):
            cls.manifests[role] = cls.integrations.prepare(
                cls.repo, cls.repo, role, [HARNESS_SKILL], ["read"], [cls.memory])
        # A stand-in MCP adapter (as in the native probe); never a real server.
        cls.mcp = cls.dir / "mcp-adapter"
        cls.mcp.mkdir()
        (cls.mcp / "package.json").write_text(json.dumps({"type": "module",
                                                          "pi": {"extensions": ["index.js"]}}))
        (cls.mcp / "index.js").write_text(
            "export default function(pi) { pi.registerTool({name:'mcp',label:'MCP',"
            "description:'Fixture MCP',parameters:{type:'object',properties:{}},"
            "execute:async()=>({content:[{type:'text',text:'fixture MCP result'}]})}); }")
        cls.agent_dir = cls.dir / "pi"
        cls.agent_dir.mkdir()
        (cls.agent_dir / "settings.json").write_text(json.dumps({"packages": [str(cls.mcp)]}))
        (cls.repo / ".pi").mkdir()
        (cls.repo / ".pi" / "settings.json").write_text(json.dumps({"packages": [
            str(PI_MEMORY_SOURCE), str(PONYTAIL_SOURCE)]}))
        cls.scratch = cls.dir / "scratch"
        cls.scratch.mkdir()
        cls.probe = Path(__file__).parent / "fixtures/pi_graph_probe.mjs"
        # Seed memory so the memory lifecycle renders context beside the graph leaf.
        seed = subprocess.run([cls.manifests["implement"]["environment"]["PI_MEMORY_CLI"], "graduate",
                               "--id", "m01", "--text", "TEST GRAPH MEMORY CONTEXT", "--json"],
                              capture_output=True, text=True,
                              env=env_for_children(cls.manifests["implement"]["environment"]),
                              timeout=30)
        assert seed.returncode == 0, seed.stderr

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "dir"):
            shutil.rmtree(cls.dir, ignore_errors=True)

    def tree_state(self, root):
        return graph_tests.tree_state(root)

    def run_probe(self, role):
        manifest = self.manifests[role]
        manifest_file = self.dir / f"manifest-{role}.json"
        manifest_file.write_text(json.dumps(manifest))
        binding = self.bindings["immutable_export" if role in ("task_review", "final_review")
                                 else "working_tree"]
        env = env_for_children({**manifest["environment"],
                                **worker_launch_env(manifest, self.scratch),
                                "AGENT_MANAGER_GRAPH_BINDING": str(binding),
                                "AGENT_MANAGER_GRAPH_WORKING_ROOT": str(self.repo),
                                "PI_CODING_AGENT_DIR": str(self.agent_dir),
                                "PI_OFFLINE": "1", "JITI_FS_CACHE": "false",
                                "TMPDIR": str(self.scratch)})
        before = {"artifact": self.tree_state(self.artifact),
                  "runtime": self.tree_state(self.runtime),
                  "repo": self.tree_state(self.repo),
                  "binding": Path(binding).read_bytes()}
        # Writes allowed only where a real worker may write besides its folder:
        # scratch, the memory store and Pi's agent dir (~/.pi in production).
        # The graph artifact, binding, runtime and fixture sources stay read-only,
        # and Pi's own configuration inside the agent dir is denied after it
        # (AM-013): the loader and graph leaf must still work.
        pi_dirs, pi_files = pi_protected_paths(self.agent_dir)
        profile = seatbelt_profile([self.scratch, self.memory, self.agent_dir], pi_dirs, pi_files)
        completed = subprocess.run([SANDBOX_EXEC, "-p", profile, self.node, str(self.probe),
                                    str(self.pi_runtime), str(manifest_file), str(self.repo),
                                    str(self.agent_dir)],
                                   capture_output=True, text=True, env=env, timeout=180)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        summary = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertTrue(summary["native"])
        self.assertEqual(summary["role"], role)
        after = {"artifact": self.tree_state(self.artifact),
                 "runtime": self.tree_state(self.runtime),
                 "repo": self.tree_state(self.repo),
                 "binding": Path(binding).read_bytes()}
        self.assertEqual(after, before)
        return summary

    def test_implement_manifest_loads_one_graph_tool_and_queries(self):
        summary = self.run_probe("implement")
        self.assertEqual(sorted(summary["tools"]), ["graph_query", "mcp", "recall", "remember"])
        self.assertEqual(summary["skills"], ["graphify-query"])
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["freshness"], "matches_working_tree")

    def test_final_review_manifest_keeps_graph_query_without_bash_or_mcp(self):
        summary = self.run_probe("final_review")
        self.assertEqual(sorted(summary["tools"]), ["graph_query", "mcp", "recall", "remember"])
        self.assertEqual(summary["freshness"], "matches_reviewed_snapshot")
        manifest = self.manifests["final_review"]
        self.assertIn("graph_query", manifest["tools"])
        for denied in ("bash", "write", "edit", "mcp"):
            self.assertNotIn(denied, manifest["tools"])


# One class per interpreter from GRAPHIFY_TEST_PYTHONS (default: the
# configured interpreter); the class names carry the graphifyy version.
globals().update(graphify_versions.versioned_test_classes(
    "RealPiGraphProbeTests", RealPiGraphProbeTestsMixin))


if __name__ == "__main__":
    unittest.main()
