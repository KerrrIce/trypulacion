"""Headless manager graph preparation, payload and helper entry point (stage 3b).

Covers the headless half of docs/plans/GRAPHIFY_INTEGRATION_PLAN.md stage 3:
``Engine.prepare_graph`` runs once before initial planning in both the legacy
and the Superpowers workflow, records a compact graph reference (or an
unavailable status) on the job, never pauses the job for optional graph
context, and never rebuilds a ready graph whose binding still exists.
``Engine.consult`` carries the reference, the fixed ``query_command`` and
instructions in its decision payload — and nothing at all when graphify is
disabled, so legacy payloads stay byte-for-byte unchanged. The fixed helper
script ``agent_harness/resources/graph_query_helper.py`` runs the pure query
CLI from any working directory and refuses unknown options. Expensive builds
are faked through the stage-2 store; the real build test
(``RealQueryCommandTests_*``) is generated once per interpreter from
``GRAPHIFY_TEST_PYTHONS`` (default: the configured interpreter) — see
``tests/graphify_versions.py``. Every fixture lives under ``.test-tmp``.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

# The sibling test modules (fake providers/workers, graph fixtures) are plain
# top-level modules, importable however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import graphify_versions
import test_graph_query as graph_tests
import test_harness as legacy
import test_superpowers_engine as superpowers
from agent_harness import engine as engine_module
from agent_harness import graph_query
from agent_harness.config import Config
from agent_harness.engine import GRAPH_QUERY_HELPER, GRAPH_QUERY_INSTRUCTIONS, Engine
from agent_harness.folder import Folder
from agent_harness.graph import GraphStore, GraphifySettings
from agent_harness.store import Store
from test_integrations import integration_fixture

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-headless"
HELPER = ROOT / "agent_harness" / "resources" / "graph_query_helper.py"
GRAPHIFY_PYTHON = graph_tests.GRAPHIFY_PYTHON
HAVE_GRAPHIFY = graph_tests.HAVE_GRAPHIFY
CORE_PY = graph_tests.CORE_PY

GRAPH_PAYLOAD_KEYS = {"graph_id", "snapshot", "tree", "scope", "coverage",
                      "binding", "query_command", "instructions"}


def env_for_children():
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CEILING_DIRECTORIES": str(TMP)}


class RecordingBuilder:
    """Fake Graphify builder counting real extraction attempts."""

    def __init__(self):
        self.calls = 0

    def __call__(self, source, out_dir):
        self.calls += 1
        return graph_tests.write_fake_build(graph_tests.fake_graph(source), out_dir)


def fake_store_factory(builder=None, toolchain="fake"):
    """Replace engine.GraphStore with a store using the fake toolchain/builder.

    ``toolchain=None`` leaves the real adapter probe in place, so a missing
    interpreter surfaces as an ``unavailable`` preparation.
    """
    def factory(runtime, settings, **kwargs):
        options = dict(kwargs)
        if toolchain == "fake":
            options["toolchain"] = dict(graph_tests.FAKE_TOOLCHAIN)
        if builder is not None:
            options["builder"] = builder
        return GraphStore(runtime, settings, **options)
    return factory


class HeadlessGraphCase(unittest.TestCase):
    """A legacy headless engine over a fixture repository."""

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = graph_tests.make_repo(self.dir / "repo")
        self.now = time.time()
        self.store = Store(self.dir / "runtime")
        self.cfg = Config()
        self.providers = legacy.FakeProviders(lambda: self.now)
        self.workers = legacy.FakeWorkers(self.dir / "workers")
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers,
                             lambda: self.now)
        self.builder = RecordingBuilder()
        legacy.isolated_host_configs(self, self.dir)

    def tearDown(self):
        if self.engine.timer:
            self.engine.timer.cancel()
        self.store.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def enable(self, python=sys.executable):
        self.cfg.graphify = {"enabled": True, "python": str(python)}

    def fake_graphs(self, builder=None, toolchain="fake"):
        return mock.patch.object(engine_module, "GraphStore",
                                 fake_store_factory(builder or self.builder, toolchain))

    def finish(self, job, rounds=20):
        for _ in range(rounds):
            if not self.engine.wake():
                break
        return self.store.get(job["id"])

    def payloads(self):
        documents = []
        for call in self.providers.managers():
            documents.append(json.loads(call["prompt"].split("INPUT DATA:\n", 1)[1]))
        return documents

    def events(self):
        return [row[0] for row in self.store.db.execute("SELECT kind FROM events ORDER BY id")]

    # -- disabled configuration -------------------------------------------

    def test_disabled_config_prepares_nothing_and_payloads_have_no_graph_key(self):
        guard = mock.patch.object(engine_module, "GraphStore",
                                  side_effect=AssertionError("no graph store may be built"))
        with guard:
            job = self.finish(self.engine.add("Create greeting", self.repo))
        self.assertEqual(job["status"], "completed", job)
        self.assertNotIn("graph", job)
        payloads = self.payloads()
        self.assertGreaterEqual(len(payloads), 2)
        for payload in payloads:
            self.assertNotIn("graph", payload)
        self.assertFalse((self.store.root / "graphs").exists())
        self.assertNotIn("graph_prepared", self.events())
        self.assertEqual(self.builder.calls, 0)

    # -- enabled configuration --------------------------------------------

    def test_enabled_prepares_once_before_planning_and_payload_carries_reference(self):
        self.enable()
        with self.fake_graphs():
            job = self.finish(self.engine.add("Create greeting", self.repo))
        self.assertEqual(job["status"], "completed", job)
        record = job["graph"]
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["prepared_for"], "plan")
        self.assertEqual(set(record), {"status", "prepared_for", "binding", "graph_id",
                                       "snapshot", "tree", "scope", "corpus_digest",
                                       "coverage"})
        self.assertEqual(record["scope"], ".")
        self.assertEqual(record["coverage"]["indexed_files"], 2)
        self.assertTrue(Path(record["binding"]).is_file())
        document = json.loads(Path(record["binding"]).read_text(encoding="utf-8"))
        self.assertEqual(document["graph_id"], record["graph_id"])
        self.assertEqual(document["snapshot"], record["snapshot"])
        self.assertEqual(document["corpus_digest"], record["corpus_digest"])
        # Exactly one build for the whole job, and it happened before the plan
        # decision: the very first payload already references it.
        self.assertEqual(self.builder.calls, 1)
        events = self.events()
        self.assertLess(events.index("graph_prepared"), events.index("manager_decided"))
        payloads = self.payloads()
        self.assertGreaterEqual(len(payloads), 2)
        for payload in payloads:
            reference = payload["graph"]
            self.assertEqual(set(reference), GRAPH_PAYLOAD_KEYS, reference)
            self.assertEqual(reference["graph_id"], record["graph_id"])
            self.assertEqual(reference["snapshot"], record["snapshot"])
            self.assertEqual(reference["tree"], record["tree"])
            self.assertEqual(reference["scope"], record["scope"])
            self.assertEqual(reference["coverage"], record["coverage"])
            self.assertEqual(reference["binding"], record["binding"])
            self.assertEqual(reference["instructions"], GRAPH_QUERY_INSTRUCTIONS)
            self.assertLessEqual(len(reference["instructions"]), 600)
            command = shlex.split(reference["query_command"])
            self.assertEqual(command[0], sys.executable)
            self.assertEqual(Path(command[1]), HELPER)
            self.assertEqual(command[2:], ["--binding", record["binding"],
                                           "--question", "..."])
            # A reference only: no graph body, nodes, edges or vocabulary.
            body = json.dumps(reference)
            for forbidden in ("nodes", "edges", "vocabulary", "source_location"):
                self.assertNotIn(forbidden, body)
        # The referenced binding answers through the pure query helper.
        with graph_tests.fake_adapter():
            outcome = graph_query.run_query(record["binding"], question="what does helper do")
            self.assertEqual(outcome["status"], "ok", outcome)
            self.assertEqual(outcome["graph_id"], record["graph_id"])

    def test_restart_reuses_a_ready_graph_and_never_rebuilds(self):
        self.enable()
        with self.fake_graphs():
            job = self.finish(self.engine.add("Create greeting", self.repo))
            self.assertEqual(self.builder.calls, 1)
            restarted = Engine(self.cfg, self.store, self.providers, self.workers,
                               lambda: self.now)
            record = restarted.prepare_graph(self.store.get(job["id"]), "plan")
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["binding"], job["graph"]["binding"])
        self.assertEqual(self.builder.calls, 1)  # no second build, no re-export
        # Even a lost record reuses the published artifact instead of rebuilding.
        job.pop("graph")
        with self.fake_graphs():
            fresh = self.engine.prepare_graph(job, "plan")
        self.assertEqual(fresh["status"], "ready")
        self.assertTrue(Path(fresh["binding"]).is_file())
        self.assertEqual(self.builder.calls, 1)

    def test_unavailable_toolchain_records_status_and_planning_proceeds(self):
        missing = self.dir / "no-graphify" / "python"
        self.cfg.graphify = {"enabled": True, "python": str(missing)}
        with self.fake_graphs(toolchain=None):
            job = self.finish(self.engine.add("Create greeting", self.repo))
        self.assertEqual(job["status"], "completed", job)  # planning proceeded
        self.assertTrue(self.workers.started)
        self.assertEqual(job["graph"]["status"], "unavailable")
        self.assertEqual(job["graph"]["prepared_for"], "plan")
        self.assertIn("not found", job["graph"]["reason"])
        self.assertIn("graph_unavailable", self.events())
        self.assertNotIn("graph_prepared", self.events())
        for payload in self.payloads():
            self.assertEqual(set(payload["graph"]), {"status", "reason"})
            self.assertEqual(payload["graph"]["status"], "unavailable")
        self.assertFalse((self.store.root / "graphs").exists())


class SuperpowersGraphCase(unittest.TestCase):
    """The integrated workflow prepares the same graph context at its plan."""

    def setUp(self):
        self.temp = __import__("tempfile").TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        legacy.git(self.repo, "init", "-q")
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "core.py").write_text(CORE_PY, encoding="utf-8")
        self.cfg.standing_grants["paths"] = [str(self.memory)]
        self.cfg.graphify = {"enabled": True, "python": sys.executable}
        self.store = Store(self.root / "runtime")
        self.providers = superpowers.Providers(lambda: 1_900_000_000)
        self.workers = superpowers.Workers(self.root / "workers")
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers,
                             lambda: 1_900_000_000)
        self.builder = RecordingBuilder()
        # The manager consult resolves the host CLI before every launch:
        # fake supervisor CLIs on a controlled PATH, never the real ones.
        legacy.isolated_host_configs(self, self.root)
        self.spec = self.root / "approved-spec.md"
        self.spec.write_text("Create a greeting. Use existing tests; no Git publication.")

    def tearDown(self):
        if self.engine.timer:
            self.engine.timer.cancel()
        self.store.db.close()
        self.temp.cleanup()

    def finish(self, job):
        for _ in range(40):
            self.engine.wake()
            job = self.store.get(job["id"])
            if job["status"] in ("completed", "paused_input", "paused_error",
                                 "paused_review", "paused_config"):
                return job
        self.fail("Workflow did not reach a stable outcome")

    def test_integrated_plan_prepares_graph_and_carries_the_payload_reference(self):
        with mock.patch.object(engine_module, "GraphStore",
                               fake_store_factory(self.builder)):
            job = self.finish(self.engine.add("greeting", self.repo, spec=self.spec))
        self.assertEqual(job["status"], "completed", job)
        record = job["graph"]
        self.assertEqual(record["status"], "ready")
        self.assertEqual(record["scope"], ".")
        self.assertEqual(record["coverage"]["indexed_files"], 1)  # lib/core.py
        self.assertEqual(self.builder.calls, 1)
        plan_payload = json.loads(
            self.providers.calls[0]["prompt"].split("INPUT DATA:\n", 1)[1])
        reference = plan_payload["graph"]
        self.assertEqual(set(reference), GRAPH_PAYLOAD_KEYS)
        self.assertEqual(reference["graph_id"], record["graph_id"])
        self.assertEqual(reference["binding"], record["binding"])
        command = shlex.split(reference["query_command"])
        self.assertEqual(Path(command[1]), HELPER)
        self.assertTrue(Path(reference["binding"]).is_file())


class HelperScriptTests(unittest.TestCase):
    """The fixed helper entry point, run by absolute path from any cwd."""

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = graph_tests.make_repo(self.dir / "repo")
        self.unrelated = self.dir / "unrelated"
        self.unrelated.mkdir()
        self.store = GraphStore(self.dir / "runtime",
                                GraphifySettings(enabled=True, python=GRAPHIFY_PYTHON),
                                toolchain=dict(graph_tests.FAKE_TOOLCHAIN),
                                builder=RecordingBuilder())
        result = self.store.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        self.binding = self.store.write_binding(result)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def helper(self, argv, cwd=None):
        return subprocess.run([sys.executable, str(HELPER), *argv],
                              capture_output=True, text=True, cwd=str(cwd or self.unrelated),
                              env=env_for_children(), timeout=120)

    def test_runs_from_an_unrelated_working_directory(self):
        process = self.helper(["--binding", str(self.binding), "--seed", "core"])
        self.assertEqual(process.returncode, 0, process.stderr)
        lines = process.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, process.stdout)
        outcome = json.loads(lines[0])
        self.assertEqual(outcome["schema"], "agent-manager-graph-query/1")
        self.assertEqual(outcome["graph_id"],
                         json.loads(self.binding.read_text())["graph_id"])
        if HAVE_GRAPHIFY:
            self.assertEqual(outcome["status"], "ok", outcome)
            self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")
        else:
            self.assertIn(outcome["status"], ("ok", "query_failed"))

    def test_rejects_graph_python_and_build_options(self):
        for option in (["--graph", str(self.repo)],
                       ["--python", sys.executable],
                       ["--interpreter", sys.executable],
                       ["--build"],
                       ["--prepare"],
                       ["--scope", "."]):
            with self.subTest(option=option):
                process = self.helper(["--binding", str(self.binding),
                                       "--question", "helper", *option])
                self.assertEqual(process.returncode, 2, process.stdout)
                self.assertIn("unrecognized arguments", process.stderr)

    def test_accepts_binding_and_query_arguments_only(self):
        # Only a real graphify interpreter answers with the query echo; the
        # configured one is a HOME-relative default (uv tool) a clean runner
        # does not have, and then the helper reports query_failed without it.
        if not HAVE_GRAPHIFY:
            self.skipTest(f"Requires the graphify interpreter at {GRAPHIFY_PYTHON} "
                          "(set AGENT_HARNESS_GRAPHIFY_PYTHON to override)")
        process = self.helper(["--binding", str(self.binding), "--seed", "helper",
                               "--mode", "dfs", "--depth", "1"])
        self.assertEqual(process.returncode, 0, process.stderr)
        outcome = json.loads(process.stdout.strip())
        self.assertEqual(outcome["schema"], "agent-manager-graph-query/1")
        self.assertEqual(outcome["query"]["seeds"], ["helper"])
        self.assertEqual(outcome["query"]["mode"], "dfs")
        self.assertEqual(outcome["query"]["depth"], 1)


class RealQueryCommandTestsMixin:
    """The payload's literal query_command works end to end on a real build,
    generated once per interpreter (``RealQueryCommandTests_*``)."""

    def setUp(self):
        self.dir = TMP / "-".join(self.id().split(".")[-2:])
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = graph_tests.make_repo(self.dir / "repo")
        self.now = time.time()
        self.store = Store(self.dir / "runtime")
        self.cfg = Config()
        self.cfg.graphify = {"enabled": True, "python": self.GRAPHIFY_PYTHON}
        self.providers = legacy.FakeProviders(lambda: self.now)
        self.workers = legacy.FakeWorkers(self.dir / "workers")
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers,
                             lambda: self.now)

    def tearDown(self):
        if self.engine.timer:
            self.engine.timer.cancel()
        self.store.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def finish(self, job, rounds=20):
        for _ in range(rounds):
            if not self.engine.wake():
                break
        return self.store.get(job["id"])

    def test_payload_query_command_runs_from_an_unrelated_directory(self):
        job = self.finish(self.engine.add("Create greeting", self.repo))
        self.assertEqual(job["status"], "completed", job)
        record = job["graph"]
        self.assertEqual(record["status"], "ready", record)
        prompt = self.providers.managers()[0]["prompt"]
        reference = json.loads(prompt.split("INPUT DATA:\n", 1)[1])["graph"]
        argv = shlex.split(reference["query_command"])
        self.assertEqual(argv[0], sys.executable)
        argv[-1] = "what does helper do"  # replace the literal "..." question
        cwd = self.dir / "unrelated"
        cwd.mkdir()
        process = subprocess.run(argv, capture_output=True, text=True, cwd=str(cwd),
                                  env=env_for_children(), timeout=180)
        self.assertEqual(process.returncode, 0, process.stderr)
        outcome = json.loads(process.stdout.strip())
        self.assertEqual(outcome["status"], "ok", outcome)
        self.assertEqual(outcome["graph_id"], record["graph_id"])
        self.assertEqual(outcome["binding"]["snapshot"], record["snapshot"])
        self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")
        self.assertTrue(outcome["sources"])
        self.assertIn("navigation hints", outcome["note"])


# One class per interpreter from GRAPHIFY_TEST_PYTHONS (default: the
# configured interpreter); the class names carry the graphifyy version.
globals().update(graphify_versions.versioned_test_classes(
    "RealQueryCommandTests", RealQueryCommandTestsMixin))


if __name__ == "__main__":
    unittest.main()
