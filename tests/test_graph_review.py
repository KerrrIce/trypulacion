"""Review/retry/resume graph pinning, decision payloads, archives and the
retention references (stage 5).

Covers the workflow half of docs/plans/GRAPHIFY_INTEGRATION_PLAN.md stage 5:
an unchanged resume and a transient review retry reuse the previous call's
exact graph binding (a retry only while the immutable candidate is unchanged;
a changed candidate rebinds at the new head; a pin that no longer points at a
valid artifact holds the call like any unavailable graph), a fresh review
always binds its own review head with an immutable export, the main decision
carries a compact ``review_graph`` reference only when the reviewer's binding
tree still equals the reviewed candidate, stage archives keep graph references
(call bindings plus the job-level planning graph, ``[]`` when graphify is
off), restart and supervisor failover reuse the same job graph without a
second build. The retention preview and `graph prune --dry-run` tests that
used to live here moved to tests/test_graph_prune.py with the A1 retention
plan (expiring references, usage stamps) they now exercise.

Workflow tests use the fake provider/worker patterns of the existing engine
tests; worker-call tests run the real ``WorkerCalls`` with the detached
runner's spawn patched out (no Seatbelt needed), and one launch-level class
(``PinLaunchTests``) runs the real sandboxed runner and therefore skips
inside a controller sandbox, like tests/test_graph_pi.py.
"""

import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# The sibling test modules (fake providers/workers, graph fixtures) are plain
# top-level modules, importable however this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_graph_headless as headless
import test_graph_pi as pi_tests
import test_graph_query as graph_tests
import test_harness as legacy
import test_superpowers_engine as superpowers
from agent_harness import cli
from agent_harness import engine as engine_module
from agent_harness import worker as worker_module
from agent_harness.engine import Engine, graph_query_command
from agent_harness.folder import Folder, REF_PREFIX
from agent_harness.graph import (
    GraphStore,
    GraphifySettings,
)
from agent_harness.integrations import HARNESS_SKILL, REVIEW_ROLES
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_integrations import integration_fixture
from test_ocr_reviewer import install_fake_ocr

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-review"

REVIEW_GRAPH_KEYS = {"graph_id", "binding", "snapshot", "tree", "scope", "query_command"}
GRAPH_REF_KEYS = {"call_id", "role", "graph_id", "binding", "artifact", "snapshot",
                  "tree", "scope", "corpus_digest", "context"}

RecordingBuilder = headless.RecordingBuilder
fake_store_factory = headless.fake_store_factory
worker_module_subprocess = worker_module.subprocess


# --------------------------------------------------------------------------
# Fake integrated workers that record graph pinning and mint call graphs
# --------------------------------------------------------------------------


class GraphWorkers(superpowers.Workers):
    """Fake integrated workers that also leave in each call spec the graph
    record a real WorkerCalls.start would have written, and record what
    binding each dispatch asked to pin."""

    def __init__(self, root):
        super().__init__(root)
        self.specs = {}
        self.starts = []
        self.tree_override = None

    def start(self, folder, stage, tools=None, *args, **kwargs):
        role = stage.get("role", "implement")
        self.starts.append({"role": role, "folder": str(folder),
                            "integration_manifest": kwargs.get("integration_manifest"),
                            "graph_binding": kwargs.get("graph_binding")})
        result = super().start(folder, stage, tools, *args, **kwargs)
        if result.get("status") != "started":
            return result
        call_id, base = result["call_id"], result["base"]
        graph = kwargs.get("graph_binding")
        if isinstance(graph, dict) and role in REVIEW_ROLES \
                and graph.get("tree") != Folder(folder).tree(base):
            graph = None  # changed candidate: a fresh binding at the new head
        if graph is None and HARNESS_SKILL in stage.get("skills", []):
            graph = {"binding": str(self.root / "bindings" / f"{call_id}.json"),
                     "graph_id": f"g-{call_id}", "snapshot": base,
                     "tree": self.tree_override or Folder(folder).tree(base),
                     "scope": ".", "corpus_digest": f"d-{call_id}",
                     "context": "immutable_export" if role in REVIEW_ROLES else "working_tree",
                     "reused": False}
        spec = {"call_id": call_id, "stage": stage,
                "integrations": kwargs.get("integration_manifest")
                or {"role": role, "skills": stage.get("skills", [])}}
        if isinstance(graph, dict):
            spec["graph"] = graph
        self.specs[call_id] = spec
        return result

    def read(self, call_id):
        return None, self.specs.get(call_id, {}), self.status(call_id)

    def graph_refs(self, call_ids):
        refs = []
        for call_id in call_ids:
            spec = self.specs.get(call_id, {})
            graph = spec.get("graph")
            if not isinstance(graph, dict):
                continue
            refs.append({"call_id": call_id,
                         "role": (spec.get("integrations") or {}).get("role")
                         or spec.get("stage", {}).get("role", "implement"),
                         "graph_id": graph.get("graph_id"), "binding": graph.get("binding"),
                         "artifact": None, "snapshot": graph.get("snapshot"),
                         "tree": graph.get("tree"), "scope": graph.get("scope"),
                         "corpus_digest": graph.get("corpus_digest"),
                         "context": graph.get("context")})
        return refs


# --------------------------------------------------------------------------
# Workflow: retry pinning, decision payloads, archives, restart and failover
# --------------------------------------------------------------------------


class WorkflowGraphCase(unittest.TestCase):
    """The integrated workflow over fake providers/workers and a fake store."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        legacy.git(self.repo, "init", "-q")
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "core.py").write_text(graph_tests.CORE_PY, encoding="utf-8")
        self.cfg.standing_grants["paths"] = [str(self.memory)]
        self.store = Store(self.root / "runtime")
        self.providers = superpowers.Providers(lambda: 1_900_000_000)
        self.workers = GraphWorkers(self.root / "workers")
        self.engine = Engine(self.cfg, self.store, self.providers, self.workers,
                             lambda: 1_900_000_000)
        self.builder = RecordingBuilder()
        self.spec = self.root / "approved-spec.md"
        self.spec.write_text("Create a greeting. Use existing tests; no Git publication.")
        legacy.isolated_host_configs(self, self.root)

    def tearDown(self):
        if self.engine.timer:
            self.engine.timer.cancel()
        self.store.db.close()
        self.temp.cleanup()

    def enable(self):
        self.cfg.graphify = {"enabled": True, "python": sys.executable}
        self.providers.selected_skills = ["ecc:error-handling", HARNESS_SKILL]

    def fake_graphs(self):
        return mock.patch.object(engine_module, "GraphStore",
                                 fake_store_factory(self.builder))

    def finish(self, job):
        for _ in range(40):
            self.engine.wake()
            job = self.store.get(job["id"])
            if job["status"] in ("completed", "paused_input", "paused_error",
                                 "paused_review", "paused_config"):
                return job
        self.fail("Workflow did not reach a stable outcome")

    def payloads(self):
        return [json.loads(call["prompt"].split("INPUT DATA:\n", 1)[1])
                for call in self.providers.calls]

    def decide_payloads(self):
        return [payload for payload in self.payloads()
                if "independent_review" in payload.get("evidence", {})]

    def test_stage_archive_references_call_graphs_and_the_job_graph(self):
        self.enable()
        with self.fake_graphs():
            job = self.finish(self.engine.add("greeting", self.repo, spec=self.spec))
        self.assertEqual(job["status"], "completed", job)
        archive = json.loads((self.store.root / "stages" / job["id"] / "001.json").read_text())
        expected_ids = [*archive["worker_calls"], *archive["review_calls"]]
        self.assertEqual([entry["call_id"] for entry in archive["graphs"]], expected_ids)
        self.assertEqual(archive["graphs"],
                         self.workers.graph_refs(expected_ids))
        self.assertEqual({entry["role"] for entry in archive["graphs"]},
                         {"implement", "task_review"})
        for entry in archive["graphs"]:
            self.assertEqual(set(entry), GRAPH_REF_KEYS)
        self.assertEqual(archive["job_graph"], job["graph"])
        self.assertEqual(archive["job_graph"]["status"], "ready")

    def test_decide_payload_carries_review_graph_only_when_trees_match(self):
        self.enable()
        with self.fake_graphs():
            job = self.finish(self.engine.add("greeting", self.repo, spec=self.spec))
        self.assertEqual(job["status"], "completed", job)
        decides = self.decide_payloads()
        self.assertEqual(len(decides), 2)  # task review and final review
        review_graphs = {spec["graph"]["binding"] for spec in self.workers.specs.values()
                         if (spec.get("integrations") or {}).get("role") in REVIEW_ROLES
                         and isinstance(spec.get("graph"), dict)}
        for payload in decides:
            reference = payload["evidence"]["review_graph"]
            self.assertEqual(set(reference), REVIEW_GRAPH_KEYS, reference)
            self.assertIn(reference["binding"], review_graphs)
            self.assertEqual(reference["query_command"],
                             graph_query_command(reference["binding"]))
            self.assertTrue(reference["query_command"].startswith(sys.executable))
            self.assertTrue(reference["query_command"].endswith(' --question "..."'))
            # A reference only: no graph body ever enters the payload.
            for forbidden in ("nodes", "edges", "vocabulary", "manifest"):
                self.assertNotIn(forbidden, json.dumps(reference))
        # A reviewer whose binding tree no longer matches the reviewed
        # candidate loses the reference; the decision itself proceeds.
        self.workers.tree_override = "0" * 40
        self.providers.calls.clear()
        with self.fake_graphs():
            mismatch = self.finish(self.engine.add("second", self.repo, spec=self.spec))
        self.assertEqual(mismatch["status"], "completed", mismatch)
        for payload in self.decide_payloads():
            self.assertNotIn("review_graph", payload["evidence"])

    def test_failed_review_retry_pins_the_graph_and_clears_it_on_success(self):
        self.enable()
        with self.fake_graphs():
            job = self.engine.add("greeting", self.repo, spec=self.spec)
            for _ in range(4):
                self.engine.wake()
            review_call = self.store.get(job["id"])["worker_call"]
            self.workers.status_by[review_call].update(
                state="failed", failure={"kind": "exhausted", "message": "quota",
                                         "reset_at": 1_900_000_100})
            self.engine.wake()
            held = self.store.get(job["id"])
            failed_spec = self.workers.specs[review_call]
            self.assertEqual(held["review_retry_graph"], failed_spec["graph"])
            self.assertEqual(held["review_retry_integrations"], failed_spec["integrations"])
            result = self.finish(held)
        self.assertEqual(result["status"], "completed", result)
        retried = [start for start in self.workers.starts
                   if start["role"] == "task_review" and start["graph_binding"]]
        self.assertEqual(len(retried), 1)
        self.assertEqual(retried[0]["graph_binding"], failed_spec["graph"])
        self.assertEqual(retried[0]["integration_manifest"], failed_spec["integrations"])
        self.assertNotIn("review_retry_graph", self.store.get(result["id"]))
        self.assertNotIn("review_retry_integrations", self.store.get(result["id"]))

    def test_restart_reuses_the_job_graph_and_never_rebuilds(self):
        self.enable()
        with self.fake_graphs():
            job = self.engine.add("greeting", self.repo, spec=self.spec)
            for _ in range(2):
                self.engine.wake()
            self.engine.timer.cancel()
            self.engine = Engine(self.cfg, self.store, self.providers, self.workers,
                                 lambda: 1_900_000_000)
            result = self.finish(job)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.builder.calls, 1)
        references = [json.dumps(payload["graph"], sort_keys=True)
                      for payload in self.payloads() if "graph" in payload]
        self.assertGreaterEqual(len(references), 3)
        self.assertEqual(set(references), {references[0]})  # one identical reference

    def test_failover_reuses_the_job_graph_and_never_rebuilds(self):
        self.enable()
        with self.fake_graphs():
            job = self.engine.add("greeting", self.repo, spec=self.spec)
            self.engine.wake()
            self.providers.blocked["claude"] = True
            result = self.finish(job)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["answered_by"]["provider"], "codex")
        self.assertEqual(self.builder.calls, 1)
        references = [json.dumps(payload["graph"], sort_keys=True)
                      for payload in self.payloads() if "graph" in payload]
        self.assertGreaterEqual(len(references), 2)
        self.assertEqual(set(references), {references[0]})

    def test_disabled_graphify_leaves_no_graph_keys_and_archives_get_empty_graphs(self):
        self.providers.selected_skills = ["ecc:error-handling"]
        job = self.finish(self.engine.add("greeting", self.repo, spec=self.spec))
        self.assertEqual(job["status"], "completed", job)
        archive = json.loads((self.store.root / "stages" / job["id"] / "001.json").read_text())
        self.assertEqual(archive["graphs"], [])
        self.assertNotIn("job_graph", archive)
        self.assertNotIn("graph", job)
        for payload in self.payloads():
            self.assertNotIn("graph", payload)
            self.assertNotIn("review_graph", payload.get("evidence", {}))
        for spec in self.workers.specs.values():
            self.assertNotIn("graph", spec)


class LegacyArchiveTests(headless.HeadlessGraphCase):
    """The legacy workflow's stage archive keeps the same graph reference
    fields (Engine.accept) with graphs: [] for its non-integrated calls."""

    def test_legacy_archive_without_graphs_gets_an_empty_list(self):
        job = self.finish(self.engine.add("Create greeting", self.repo))
        self.assertEqual(job["status"], "completed", job)
        archive = json.loads((self.store.root / "stages" / job["id"] / "001.json").read_text())
        self.assertEqual(archive["graphs"], [])
        self.assertNotIn("job_graph", archive)
        self.assertNotIn("graph", job)

    def test_legacy_archive_keeps_the_job_level_planning_graph(self):
        self.enable()
        with self.fake_graphs():
            job = self.finish(self.engine.add("Create greeting", self.repo))
        self.assertEqual(job["status"], "completed", job)
        archive = json.loads((self.store.root / "stages" / job["id"] / "001.json").read_text())
        self.assertEqual(archive["graphs"], [])  # legacy calls carry no graph record
        self.assertEqual(archive["job_graph"], job["graph"])
        self.assertEqual(archive["job_graph"]["status"], "ready")
        self.assertEqual(self.builder.calls, 1)


# --------------------------------------------------------------------------
# Real WorkerCalls pinning, with the detached runner's spawn patched out
# --------------------------------------------------------------------------


class WorkerPinCase(unittest.TestCase):
    """Graph pinning in the real WorkerCalls.start/resume/review paths.

    The detached runner needs Seatbelt and ps, both blocked inside a
    controller sandbox; these tests patch Popen so start() records the
    launch without spawning anything, which is enough to prove which
    binding each call spec (and therefore each tool environment) carries.
    """

    def setUp(self):
        self.dir = TMP / self.id().rsplit(".", 1)[-1]
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.dir)
        legacy.git(self.repo, "init", "-q", "-b", "main")
        legacy.git(self.repo, "config", "user.name", "Test")
        legacy.git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "core.py").write_text(graph_tests.CORE_PY, encoding="utf-8")
        legacy.git(self.repo, "add", "lib")
        legacy.git(self.repo, "commit", "-qm", "fixture code")
        self.cfg.graphify = {"enabled": True, "python": sys.executable}
        self.cfg.scratch_dir = str(self.dir / "scratch")
        self.home = self.dir / "home"
        self.home.mkdir()
        self.cfg.save(self.home / "config.json")
        self.store = Store(self.dir / "runtime")
        self.builds = 0
        self.graphs = GraphStore(self.store.root,
                                 GraphifySettings(enabled=True, python=sys.executable),
                                 toolchain=dict(graph_tests.FAKE_TOOLCHAIN), builder=self.builder)
        self.workers = WorkerCalls(self.cfg, self.store, self.home)
        self.workers.graph_store = lambda: self.graphs
        self.spec_file = self.dir / "approved-spec.md"
        self.spec_file.write_text("Approved fixture specification.")
        self.stage = {"title": "graph work", "task": "use the graph", "acceptance": "done",
                      "skills": [HARNESS_SKILL], "role": "implement"}

    def tearDown(self):
        self.store.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def builder(self, source, out_dir):
        self.builds += 1
        return graph_tests.write_fake_build(graph_tests.fake_graph(Path(source)), Path(out_dir))

    @contextlib.contextmanager
    def fake_runner(self):
        """Patch only worker.py's subprocess name, so git and graph fixtures
        keep the real subprocess module while the detached runner's spawn is
        recorded instead of launched."""
        class FakeProc:
            pid = 424242

        class RunnerShim:
            def __getattr__(self, name):
                return getattr(worker_module_subprocess, name)

            @staticmethod
            def Popen(*args, **kwargs):
                return FakeProc()
        with mock.patch.object(worker_module, "subprocess", RunnerShim()):
            yield

    def start(self, **kwargs):
        options = {"folder": self.repo, "stage": self.stage, "tools": ["read", "bash"],
                   "grants": [self.memory], "mode": "superpowers"}
        options.update(kwargs)
        with self.fake_runner():
            result = self.workers.start(**options)
        self.assertEqual(result["status"], "started", result)
        return result

    def finish(self, call_id):
        """Give a fake-launched call the finished status a runner would write."""
        call_dir, spec, _ = self.workers.read(call_id)
        folder = Folder(spec["folder"])
        after = folder.snapshot(f"{REF_PREFIX}/{call_id}/after", f"trypulacion {call_id} after",
                                self.workers.scratch(call_id), since=spec["base"])
        role = (spec.get("integrations") or {}).get("role", "implement")
        report = {"report_version": "2", "role": role, "summary": "checked", "complete": True,
                  "status": "done", "questions": [], "risks": "",
                  "checks": [{"command": "inspect", "passed": True, "evidence": "ok"}]}
        if role in REVIEW_ROLES:
            report.update(spec_verdict="pass", quality_verdict="pass", findings=[],
                          reviewed_base=spec["base"], reviewed_head=spec["base"])
        session_dir = self.workers.session_dir(call_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        session = session_dir / "conversation.jsonl"
        session.write_text("{}\n")
        self.workers.write_status(call_dir, state="finished", after=after,
                                  report=json.dumps(report), complete=True, session=str(session))
        return after

    def review_candidate(self):
        return Folder(self.repo).snapshot(None, "Review candidate", self.dir / "review-scratch")

    def test_unchanged_resume_pins_the_binding_after_indexed_drift(self):
        first = self.start()
        _, original, _ = self.workers.read(first["call_id"])
        self.assertEqual(original["graph"]["context"], "working_tree")
        self.assertEqual(self.builds, 1)
        # The checkout drifts after the call ended; the resume is unchanged.
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef drifted():\n    return 3\n", encoding="utf-8")
        self.finish(first["call_id"])
        with self.fake_runner():
            resumed = self.workers.resume(first["call_id"], "Continue with the same graph")
        self.assertEqual(resumed["status"], "started", resumed)
        _, spec, _ = self.workers.read(resumed["call_id"])
        self.assertEqual(spec["graph"], {**original["graph"], "reused": True})
        self.assertEqual(spec["graph"]["snapshot"], original["graph"]["snapshot"])
        self.assertEqual(spec["graph"]["tree"], original["graph"]["tree"])
        # The pinned binding names the original snapshot, not the new base:
        # the query tool discloses the drift as stale_for_working_tree.
        self.assertNotEqual(spec["graph"]["tree"], Folder(self.repo).tree(spec["base"]))
        self.assertEqual(self.builds, 1)

    def test_changed_skills_resume_prepares_a_fresh_binding_at_the_new_base(self):
        first = self.start()
        self.finish(first["call_id"])
        _, original, _ = self.workers.read(first["call_id"])
        with self.fake_runner():
            resumed = self.workers.resume(
                first["call_id"], "New assignment",
                stage={**self.stage, "skills": ["ecc:error-handling", HARNESS_SKILL]})
        self.assertEqual(resumed["status"], "started", resumed)
        _, spec, _ = self.workers.read(resumed["call_id"])
        # A changed assignment rebinds at the new base. The corpus is still
        # identical here, so the immutable artifact itself is legitimately
        # reused; only the binding is fresh, for this call's own snapshot.
        self.assertEqual(spec["graph"]["snapshot"], spec["base"])
        self.assertNotEqual(spec["graph"]["binding"], original["graph"]["binding"])
        self.assertEqual(spec["graph"]["graph_id"], original["graph"]["graph_id"])
        self.assertEqual(self.builds, 1)
        # Changed content in addition to a changed assignment rebuilds.
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef other():\n    return 4\n", encoding="utf-8")
        self.finish(resumed["call_id"])
        with self.fake_runner():
            third = self.workers.resume(
                resumed["call_id"], "Newer assignment",
                stage={**self.stage, "skills": [HARNESS_SKILL]})
        self.assertEqual(third["status"], "started", third)
        _, spec3, _ = self.workers.read(third["call_id"])
        self.assertEqual(spec3["graph"]["snapshot"], spec3["base"])
        self.assertNotEqual(spec3["graph"]["graph_id"], original["graph"]["graph_id"])
        self.assertEqual(self.builds, 2)

    def test_changed_assignment_without_the_graph_skill_gets_no_graph(self):
        first = self.start()
        self.finish(first["call_id"])
        with self.fake_runner():
            resumed = self.workers.resume(
                first["call_id"], "Plain assignment",
                stage={**self.stage, "skills": ["ecc:error-handling"]}, tools=["read", "bash"])
        self.assertEqual(resumed["status"], "started", resumed)
        _, spec, _ = self.workers.read(resumed["call_id"])
        self.assertNotIn("graph", spec)
        self.assertNotIn("graph_query", spec["tools"])
        self.assertEqual(self.builds, 1)

    def test_review_retry_reuses_the_binding_for_an_unchanged_candidate(self):
        head = self.review_candidate()
        first = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                           since=head, review_head=head)
        _, original, _ = self.workers.read(first["call_id"])
        self.assertEqual(original["graph"]["context"], "immutable_export")
        self.assertEqual(self.builds, 1)
        same = self.review_candidate()
        self.assertEqual(Folder(self.repo).tree(same), Folder(self.repo).tree(head))
        retry = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                           since=same, review_head=same,
                           integration_manifest=original["integrations"],
                           graph_binding=original["graph"])
        _, spec, _ = self.workers.read(retry["call_id"])
        self.assertEqual(spec["graph"], {**original["graph"], "reused": True})
        self.assertEqual(self.builds, 1)

    def test_review_retry_with_a_changed_candidate_gets_a_fresh_binding(self):
        head = self.review_candidate()
        first = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                           since=head, review_head=head)
        _, original, _ = self.workers.read(first["call_id"])
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef changed():\n    return 5\n", encoding="utf-8")
        changed = self.review_candidate()
        self.assertNotEqual(Folder(self.repo).tree(changed), original["graph"]["tree"])
        retry = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                           since=changed, review_head=changed,
                           integration_manifest=original["integrations"],
                           graph_binding=original["graph"])
        _, spec, _ = self.workers.read(retry["call_id"])
        self.assertEqual(spec["graph"]["snapshot"], spec["base"])
        self.assertEqual(spec["graph"]["tree"], Folder(self.repo).tree(changed))
        self.assertEqual(spec["graph"]["context"], "immutable_export")
        self.assertNotEqual(spec["graph"]["binding"], original["graph"]["binding"])
        self.assertTrue(Path(spec["graph"]["binding"]).is_file())
        self.assertEqual(self.builds, 2)

    def test_pinned_binding_without_a_valid_artifact_continues_without_graph(self):
        first = self.start()
        _, original, _ = self.workers.read(first["call_id"])
        self.finish(first["call_id"])
        existing = {path.parent.name for path in self.workers.calls.glob("*/call.json")}
        document = json.loads(Path(original["graph"]["binding"]).read_text())
        shutil.rmtree(document["artifact"])
        with self.fake_runner():
            resumed = self.workers.resume(first["call_id"], "Continue")
        self.assertEqual(resumed["status"], "started")
        self.assertTrue(any("invalid_artifact" in warning for warning in resumed["warnings"]))
        _, spec, _ = self.workers.read(resumed["call_id"])
        self.assertNotIn("graph", spec)
        self.assertNotIn("graph_query", spec["tools"])
        self.assertNotIn(HARNESS_SKILL, spec["integrations"]["skills"])
        self.assertEqual(spec["graph_unavailable"]["status"], "invalid_artifact")
        # The pinned artifact is not rebuilt; the original call stays intact.
        self.assertEqual({path.parent.name for path in self.workers.calls.glob("*/call.json")},
                         existing | {resumed["call_id"]})
        self.assertIn(HARNESS_SKILL, original["integrations"]["skills"])
        self.assertEqual(self.builds, 1)

    def test_fresh_interactive_review_binds_its_own_head_not_the_implementation_graph(self):
        implementer = self.start()
        _, implementation, _ = self.workers.read(implementer["call_id"])
        # The implementer changed an indexed file after its base snapshot.
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef added():\n    return 9\n", encoding="utf-8")
        self.finish(implementer["call_id"])
        with self.fake_runner():
            review = self.workers.review(implementer["call_id"], self.spec_file)
        self.assertEqual(review["status"], "started", review)
        _, spec, _ = self.workers.read(review["call_id"])
        folder = Folder(self.repo)
        self.assertEqual(spec["graph"]["context"], "immutable_export")
        self.assertEqual(spec["graph"]["tree"], folder.tree(review["reviewed_head"]))
        self.assertEqual(spec["graph"]["snapshot"], spec["base"])
        self.assertNotEqual(spec["graph"]["tree"], implementation["graph"]["tree"])
        self.assertNotEqual(spec["graph"]["binding"], implementation["graph"]["binding"])
        self.assertEqual(self.builds, 2)

    def test_graph_refs_read_call_specs_and_skip_graphless_or_unknown_ids(self):
        plain = self.start(stage={**self.stage, "skills": ["ecc:error-handling"]})
        head = self.review_candidate()
        selected = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                              since=head, review_head=head)
        refs = self.workers.graph_refs([plain["call_id"], selected["call_id"], "abcdef123456"])
        self.assertEqual([entry["call_id"] for entry in refs], [selected["call_id"]])
        entry = refs[0]
        self.assertEqual(set(entry), GRAPH_REF_KEYS)
        self.assertEqual(entry["role"], "task_review")
        self.assertEqual(entry["context"], "immutable_export")
        document = json.loads(Path(entry["binding"]).read_text())
        self.assertEqual(entry["artifact"], document["artifact"])
        self.assertEqual(entry["graph_id"], document["graph_id"])
        self.assertTrue(Path(entry["artifact"]).is_dir())
        self.assertEqual(entry["scope"], ".")


# --------------------------------------------------------------------------
# Real sandboxed runner: the tool environment points at the pinned binding
# --------------------------------------------------------------------------


class StageBindingDispatchTests(WorkerPinCase):
    """Task 7b dispatch distribution: a fresh selected call reuses the newest
    stage binding whose indexed tree and scope equal the call's base; a
    different base or scope falls back to the per-call prepare."""

    def publish_stage_binding(self, stage_id="job-1:1", commit=None):
        """Accept and refresh one stage the way acceptance does, through the
        same runtime the worker calls read."""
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
                    "head": legacy.git(self.repo, "rev-parse", "HEAD")}
        session = contexts.open_session(identity)
        contexts.append_event(session["session_id"],
                              {"kind": "worker_call_started", "event_id": "e1",
                               "payload": {}})
        commit = commit or legacy.git(self.repo, "rev-parse", "HEAD")
        bridges = self.dir / "bridges"
        bridges.mkdir(exist_ok=True)
        queue = MaintenanceQueue(
            self.cfg, self.store, executor=FakeExecutor(),
            adapter=UnavailableMemoryAdapter(), bridge_dir=str(bridges),
            graph_store_factory=lambda task: self.graphs)
        task = queue.enqueue_stage(session["session_id"], stage_id, commit, 1)
        outcome = queue.run(task["task_id"])
        self.assertEqual(outcome["state"], "done", outcome)
        published = read_stage_bindings(self.store.root)
        self.assertEqual(len(published), 1)
        return commit, published[0]

    def test_dispatch_reuses_an_exact_base_stage_binding(self):
        commit, stage_binding = self.publish_stage_binding()
        # The next stage starts from exactly the accepted tree: the setup
        # fixture's untracked bookkeeping file is not part of it.
        (self.repo / ".dev-repo.json").unlink(missing_ok=True)
        builds_before = self.builds
        result = self.start()
        _, spec, _ = self.workers.read(result["call_id"])
        graph = spec["graph"]
        # The newest stage binding whose indexed tree equals this call's base
        # is reused verbatim: same binding document, accepted snapshot, tree.
        self.assertTrue(graph["reused"])
        self.assertEqual(graph["binding"], stage_binding["binding"])
        self.assertEqual(graph["snapshot"], commit)
        self.assertEqual(graph["tree"], stage_binding["tree"])
        self.assertEqual(graph["scope"], ".")
        self.assertEqual(graph["context"], "working_tree")
        # The accepted commit is never the call's own snapshot commit (that is
        # always fresh); their TREES are equal — that is the exact base.
        self.assertNotEqual(graph["snapshot"], spec["base"])
        self.assertEqual(Folder(self.repo).tree(spec["base"]), stage_binding["tree"])
        self.assertEqual(self.builds, builds_before)  # no second build

    def test_dispatch_falls_back_when_the_base_tree_differs(self):
        self.publish_stage_binding()
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef later():\n    return 9\n", encoding="utf-8")
        legacy.git(self.repo, "add", ".")
        legacy.git(self.repo, "commit", "-qm", "move on")
        builds_before = self.builds
        result = self.start()
        _, spec, _ = self.workers.read(result["call_id"])
        graph = spec["graph"]
        self.assertFalse(graph["reused"])
        self.assertEqual(graph["snapshot"], spec["base"])  # a fresh per-call prepare
        self.assertEqual(self.builds, builds_before + 1)

    def test_dispatch_falls_back_when_the_scope_differs(self):
        from agent_harness import graph as graph_module
        # A hand-published stage binding for another scope of the same tree:
        # the scope must match too, or dispatch falls back.
        head = legacy.git(self.repo, "rev-parse", "HEAD")
        prepared = self.graphs.prepare(Folder(self.repo), scope="lib")
        self.assertEqual(prepared["status"], "ready", prepared)
        binding_path = self.graphs.write_binding(prepared, context="working_tree")
        graph_module.write_stage_binding(self.store.root, {
            "schema": graph_module.STAGE_BINDING_SCHEMA,
            "task_id": "mt-scopetest01", "stage_id": "job-9:1",
            "repository": {"id": prepared["binding"]["repository"]["id"]},
            "worktree": {"root": str(Folder(self.repo).root)},
            "scope": "lib", "snapshot": head,
            "tree": legacy.git(self.repo, "rev-parse", f"{head}^{{tree}}"),
            "graph_id": prepared["graph_id"], "artifact": prepared["artifact"],
            "binding": str(binding_path), "created_at": time.time()})
        builds_before = self.builds
        result = self.start()
        _, spec, _ = self.workers.read(result["call_id"])
        graph = spec["graph"]
        self.assertFalse(graph["reused"])
        self.assertEqual(graph["snapshot"], spec["base"])
        self.assertEqual(graph["scope"], ".")
        self.assertEqual(self.builds, builds_before + 1)

    def test_stage_binding_temporary_names_are_unique_per_write(self):
        """7b review carry-over: the atomic publish's temporary name carries a
        uuid component, so two concurrent writes of one task's binding (the
        bridge's background refresh beside a controller write) can never
        share a temporary file — the pid alone does not distinguish them."""
        from agent_harness import graph as graph_module
        record = {"schema": graph_module.STAGE_BINDING_SCHEMA, "task_id": "mt-tmpname01",
                  "stage_id": "job-1:1", "repository": {"id": "r-fixture"},
                  "worktree": {"root": str(self.repo)}, "scope": ".",
                  "snapshot": "c1", "tree": "t1", "graph_id": "g-one",
                  "artifact": "/nowhere", "binding": "/nowhere.json",
                  "created_at": 1.0}
        real_replace, names = os.replace, []

        def recording(source, target):
            names.append(Path(source).name)
            return real_replace(source, target)

        with mock.patch("agent_harness.graph.os.replace", side_effect=recording):
            graph_module.write_stage_binding(self.store.root, record)
            graph_module.write_stage_binding(self.store.root, dict(record, created_at=2.0))
        self.assertEqual(len(names), 2)
        self.assertNotEqual(names[0], names[1])

    def test_dispatch_reuse_parses_each_candidate_binding_once(self):
        """8a/7b review carry-over: `_stage_binding_reuse` reads and parses
        each candidate binding document exactly once on the reuse path (the
        validity check and the corpus-digest read shared one parse)."""
        commit, stage_binding = self.publish_stage_binding()
        (self.repo / ".dev-repo.json").unlink(missing_ok=True)
        binding_path = Path(stage_binding["binding"])
        reads = []
        real_read = Path.read_text

        def counting_read(self, *args, **kwargs):
            if self == binding_path:
                reads.append(str(self))
            return real_read(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting_read):
            self.start()
        self.assertEqual(reads, [str(binding_path)])  # parsed exactly once

    def test_a_resumed_calls_pinned_binding_survives_a_newer_stage_refresh(self):
        first = self.start()
        _, original, _ = self.workers.read(first["call_id"])
        self.finish(first["call_id"])
        # The checkout moves and a NEW stage refresh publishes a newer stage
        # binding at the newer tree.
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef newer():\n    return 4\n", encoding="utf-8")
        legacy.git(self.repo, "add", ".")
        legacy.git(self.repo, "commit", "-qm", "newer stage")
        self.publish_stage_binding(stage_id="job-2:1")
        with self.fake_runner():
            resumed = self.workers.resume(first["call_id"], "Continue with the same graph")
        self.assertEqual(resumed["status"], "started", resumed)
        _, spec, _ = self.workers.read(resumed["call_id"])
        # The running/resumed conversation keeps its immutable pin — the newer
        # stage binding never silently rebinds it.
        self.assertEqual(spec["graph"], {**original["graph"], "reused": True})
        self.assertEqual(spec["graph"]["snapshot"], original["graph"]["snapshot"])


class OcrReviewDispatchTests(WorkerPinCase):
    """Task 8b: the interactive review dispatches to the configured backend.
    With `ocr` the review runs 8a's fake binary synchronously (no LLM call)
    and records a review record under calls/ — no Pi reviewer call exists;
    the default `pi` path stays exactly as before, its recorded backend
    beside it."""

    def setUp(self):
        super().setUp()
        self.cfg.review_backend = "pi"  # inherited WorkerPinCase tests keep the Pi backend

    def use_ocr(self, *, preview=("greeting.txt",), result="result_complete.json"):
        """Select the OCR backend for the rest of this test, backed by the
        fake `ocr` binary serving the given result/preview."""
        self.cfg.review_backend = "ocr"
        self.cfg.ocr_bin = str(install_fake_ocr(self.dir / "bin-ocr",
                                                preview=list(preview), result=result))

    def implement(self):
        """A recorded, ended implementation call the review reads."""
        with self.fake_runner():
            started = self.workers.start(folder=self.repo, stage=self.stage,
                                         tools=["read", "bash"], grants=[self.memory],
                                         mode="superpowers")
        self.assertEqual(started["status"], "started", started)
        (self.repo / "greeting.txt").write_text("hello\n", encoding="utf-8")
        self.finish(started["call_id"])
        return started

    def ocr_review(self, call):
        result = self.workers.review(call["call_id"], self.spec_file)
        self.assertEqual(result["backend"], "ocr", result)
        return result

    def test_ocr_backend_records_a_review_without_any_pi_call(self):
        self.use_ocr()
        call = self.implement()
        result = self.ocr_review(call)
        self.assertEqual(result["status"], "reviewed", result.get("failure"))
        review = result["result"]
        self.assertTrue(review["complete"])
        self.assertEqual(review["quality_verdict"], "pass")
        self.assertEqual(review["reviewed_base"], result["reviewed_base"])
        # No Pi reviewer call exists: exactly the implementer and the review
        # record, the latter marked backend ocr with the review role.
        self.assertEqual(sorted(p.name for p in self.workers.calls.iterdir()),
                         sorted([call["call_id"], result["review_id"]]))
        _, spec, status = self.workers.read(result["review_id"])
        self.assertEqual((spec["backend"], spec["stage"]["role"]),
                         ("ocr", "task_review"))
        self.assertEqual(status["state"], "finished")
        self.assertEqual(status["report"], json.dumps(review))
        # the evidence package carries the same provenance as the Pi path's
        package = json.loads(Path(result["evidence_package"]).read_text())
        self.assertEqual(package["implementer_call"], call["call_id"])
        self.assertEqual([entry["call_id"] for entry in package["execution_evidence"]],
                         [call["call_id"]])
        self.assertEqual(package["base"], result["reviewed_base"])
        # the raw run and normalized result are stored beside the package
        stem = Path(result["evidence_package"]).stem
        beside = Path(result["evidence_package"]).parent
        self.assertTrue((beside / f"{stem}.ocr-run.json").is_file())
        written = json.loads((beside / f"{stem}.ocr-result.json").read_text())
        self.assertEqual(written, review)

    def test_ocr_review_digest_shows_backend_model_and_findings_with_lines(self):
        self.use_ocr(result="result_with_findings.json")
        call = self.implement()
        result = self.ocr_review(call)
        self.assertEqual(result["status"], "reviewed")
        self.assertEqual(result["result"]["quality_verdict"], "fail")
        text = self.workers.show(result["review_id"])
        self.assertIn("backend: ocr", text)
        self.assertIn("model: glm-5.3", text)
        self.assertIn("reviewed range:", text)
        self.assertIn("reviewed tree:", text)
        self.assertIn("coverage: complete", text)
        self.assertIn("quality: fail", text)
        self.assertIn("[critical] app.py:3", text)
        self.assertIn("specification acceptance: manager", text)

    def test_ocr_unknown_completeness_is_held_and_shows_the_failure(self):
        self.use_ocr(result="result_unknown_coverage.json")
        call = self.implement()
        result = self.ocr_review(call)
        self.assertEqual(result["status"], "held")
        self.assertFalse(result["result"]["complete"])
        self.assertEqual(result["result"]["failure"]["kind"], "unknown_coverage")
        text = self.workers.show(result["review_id"])
        self.assertIn("complete: no", text)
        self.assertIn("unknown_coverage", text)

    def test_pi_backend_default_records_the_backend_and_stays_a_call(self):
        call = self.implement()  # the default backend stays "pi"
        with self.fake_runner():
            result = self.workers.review(call["call_id"], self.spec_file)
        self.assertEqual(result["status"], "started", result)
        _, spec, _ = self.workers.read(result["call_id"])
        self.assertEqual(spec["review_backend"], "pi")
        self.assertNotIn("backend", spec)

    def test_reviewed_tree_reads_both_backends(self):
        self.use_ocr()
        call = self.implement()
        result = self.ocr_review(call)
        package = json.loads(Path(result["evidence_package"]).read_text())
        tree, report = self.workers.reviewed_tree(result["review_id"])
        self.assertEqual(tree, Folder(self.repo).tree(package["head"]))
        self.assertEqual(report["backend"], "ocr")
        # the Pi backend names the reviewed head's tree
        self.cfg.review_backend = "pi"
        with self.fake_runner():
            reviewed = self.workers.review(call["call_id"], self.spec_file)
        head = self.finish(reviewed["call_id"])
        _, spec, _ = self.workers.read(reviewed["call_id"])
        self.assertEqual(spec["review_backend"], "pi")
        tree, report = self.workers.reviewed_tree(reviewed["call_id"])
        self.assertEqual(tree, Folder(self.repo).tree(head))
        self.assertEqual(report["spec_verdict"], "pass")

    def test_reviewed_tree_refuses_a_pi_report_without_a_reviewed_head(self):
        # 8c minor (8b review): a Pi report that names no reviewed head is
        # refused with a clear ValueError, not the bare KeyError the dict
        # lookup raised.
        call_dir = self.workers.calls / "00000abc0001"
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": "00000abc0001", "folder": str(self.repo),
             "repository": str(self.repo), "cwd": str(self.repo),
             "stage": {"title": "t", "task": "x", "acceptance": "y",
                       "role": "task_review"},
             "tools": [], "writable_paths": [], "base": "b" * 40,
             "created_at": 1.0}))
        report = {"report_version": "2", "role": "task_review", "summary": "reviewed",
                  "complete": True, "status": "done", "questions": [], "risks": "",
                  "checks": [{"command": "inspect", "passed": True, "evidence": "ok"}],
                  "spec_verdict": "pass", "quality_verdict": "pass", "findings": []}
        assert "reviewed_head" not in report
        self.workers.write_status(call_dir, state="finished", created_at=1.0,
                                  finished_at=2.0, report=json.dumps(report))
        with self.assertRaises(ValueError) as raised:
            self.workers.reviewed_tree("00000abc0001")
        self.assertIn("reviewed head", str(raised.exception))

    def test_ocr_report_digest_guards_a_result_without_a_failure(self):
        # 8c minor (8b review): a held version-1 result whose failure is
        # missing or not a dict still renders its digest instead of crashing
        # on failure.get — a held result never breaks `worker show`.
        result = {"backend": "ocr", "model": "glm-5.3", "reviewed_base": "b" * 40,
                  "reviewed_head": "h" * 40, "reviewed_tree": "t" * 40,
                  "complete": False,
                  "coverage": {"complete": False, "files": {}, "source": "none",
                               "reason": "no per-file completion"},
                  "findings": [], "quality_verdict": "unknown",
                  "artifacts": {"raw_output": "/scratch/result.json"}}
        missing = result  # no failure key at all
        not_a_dict = {**result, "failure": "held"}
        for broken in (missing, not_a_dict):
            with self.subTest(failure=broken.get("failure", "<missing>")):
                lines = WorkerCalls.ocr_report_digest(broken)
                text = "\n".join(lines)
                self.assertIn("complete: no", text)
                self.assertIn("quality: unknown", text)


class PinLaunchTests(pi_tests.WorkerGraphCase):
    """Launch-level pinning checks; they need the outer host (real nested
    sandbox-exec and ps) and skip in-worker with OUTER-HOST-ONLY: through the
    shared helper in tests/host_only.py (AM-010), like tests/test_graph_pi.py."""

    def test_resumed_call_environment_points_at_the_pinned_binding(self):
        first, _ = self.start()
        _, original, _ = self.workers.read(first["call_id"])
        (self.repo / "lib" / "core.py").write_text(
            graph_tests.CORE_PY + "\n\ndef drifted():\n    return 3\n", encoding="utf-8")
        resumed = self.workers.resume(first["call_id"], "Check again with the graph")
        self.assertEqual(resumed["status"], "started", resumed)
        status = self.workers.wait(resumed["call_id"], 20)
        self.assertEqual(status["state"], "finished", status)
        seen = self.seen(resumed["call_id"])
        self.assertEqual(seen["env"]["AGENT_MANAGER_GRAPH_BINDING"], original["graph"]["binding"])
        self.assertEqual(seen["env"]["AGENT_MANAGER_GRAPH_WORKING_ROOT"], str(self.repo))
        _, spec, _ = self.workers.read(resumed["call_id"])
        self.assertEqual(spec["graph"], {**original["graph"], "reused": True})
        self.assertEqual(self.builds, 1)  # the pin reused the artifact, no rebuild

    def test_review_retry_environment_points_at_the_pinned_binding(self):
        head = self.review_candidate()
        first, _ = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                              since=head, review_head=head)
        _, original, _ = self.workers.read(first["call_id"])
        same = Folder(self.repo).snapshot(None, "Review candidate again", self.dir / "review-scratch")
        retry, _ = self.start(stage={**self.stage, "role": "task_review"}, tools=["read"],
                              since=same, review_head=same,
                              integration_manifest=original["integrations"],
                              graph_binding=original["graph"])
        seen = self.seen(retry["call_id"])
        self.assertEqual(seen["env"]["AGENT_MANAGER_GRAPH_BINDING"], original["graph"]["binding"])
        self.assertNotIn("AGENT_MANAGER_GRAPH_WORKING_ROOT", seen["env"])
        _, spec, _ = self.workers.read(retry["call_id"])
        self.assertEqual(spec["graph"], {**original["graph"], "reused": True})
        self.assertEqual(self.builds, 1)

    def review_candidate(self):
        return Folder(self.repo).snapshot(None, "Review candidate", self.dir / "review-scratch")




if __name__ == "__main__":
    unittest.main()
