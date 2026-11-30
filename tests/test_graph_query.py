"""Graph bindings, the pure bounded query helper and the graph CLI (stage 3).

Covers the manager half of docs/plans/GRAPHIFY_INTEGRATION_PLAN.md: binding
documents and their deterministic storage, ``prepare(snapshot=..., locked=...)``
binding an exact already-captured base, the read-only ``run_query`` helper
(provenance, freshness, refusals, bounding) and the ``graph`` CLI group
(read-only commands never create the runtime). Expensive builds are faked
through the stage-2 store; the real Graphify build/query tests
(``RealQueryTests_*``), the real CLI round trip and the
``python3 -m agent_harness.graph_query`` run are generated once per
interpreter from ``GRAPHIFY_TEST_PYTHONS`` (default: the configured
interpreter) — see ``tests/graphify_versions.py``. Every fixture lives under
``.test-tmp``.
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import graphify_versions

from agent_harness import cli, graph, graph_adapter, graph_query
from agent_harness.config import Config
from agent_harness.folder import Folder
from agent_harness.graph import (
    BINDING_SCHEMA,
    GraphStore,
    GraphifySettings,
    build_binding,
)
from agent_harness.graph_adapter import GraphifyTimeout
from agent_harness.store import Store

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-query"
GRAPHIFY_PYTHON = os.environ.get(
    "AGENT_HARNESS_GRAPHIFY_PYTHON", graph_adapter.DEFAULT_GRAPHIFY_PYTHON
)
GRAPHIFY_PYTHON = os.path.expanduser(GRAPHIFY_PYTHON)
HAVE_GRAPHIFY = Path(GRAPHIFY_PYTHON).exists()

CORE_PY = '''"""Core helpers."""

def helper(value):
    return value * 2

class Greeter:
    greeting = "hello"

    def greet(self, name):
        return f"{self.greeting} {name}"

def uses_helper(x):
    return helper(x) + 1
'''

CLI_PY = '''from lib.core import Greeter, helper

def main():
    g = Greeter()
    print(g.greet("world"))
    print(helper(21))
'''

DUP_PY = '''"""Another module that also defines helper."""

def helper(text):
    return text.strip()
'''

FAKE_TOOLCHAIN = {
    "version": "0.9.92",
    "python": "3.14.0",
    "code_extensions": [".py"],
    "package_file_count": 3,
    "package_digest": "f" * 64,
    "dependencies": [["networkx", "3.7"]],
}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "README.md").write_text("Test project\n", encoding="utf-8")
    (path / "lib").mkdir()
    (path / "lib" / "core.py").write_text(CORE_PY, encoding="utf-8")
    (path / "tools").mkdir()
    (path / "tools" / "cli.py").write_text(CLI_PY, encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "initial")
    return path


def fake_graph(source: Path) -> dict:
    sources = sorted(path.relative_to(source).as_posix()
                     for path in source.rglob("*.py"))
    nodes = [{"id": rel[:-len(".py")].replace("/", "_"), "label": Path(rel).stem,
              "source_file": rel, "source_location": "L1"} for rel in sources]
    edges = [{"source": nodes[0]["id"], "target": nodes[-1]["id"],
              "relation": "calls", "confidence": "EXTRACTED",
              "source_file": sources[0], "source_location": "L2"}] \
        if len(nodes) > 1 else []
    return {"nodes": nodes, "edges": edges, "input_tokens": 0, "output_tokens": 0}


def tree_state(root: Path) -> dict:
    """path -> (size, mtime_ns, sha256) for every file under root."""
    root = Path(root)
    if not root.exists():
        return {}
    state = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            state[str(path.relative_to(root))] = (
                stat.st_size, stat.st_mtime_ns, graph.file_sha256(path))
    return state


class FakeAdapter:
    """Test double for GraphifyAdapter at the graph_query call site."""

    response = None      # canned full response, when set
    raise_error = None   # exception to raise from query(), when set
    created = []
    queries = []

    def __init__(self, python=None, supported_versions=(), build_timeout=None,
                 query_timeout=None):
        self.python = python
        self.query_timeout = query_timeout
        FakeAdapter.created.append(self)

    def query(self, graph_path, *, question=None, seeds=(), mode="bfs", depth=2,
              max_nodes=200, max_edges=600):
        FakeAdapter.queries.append({"graph": str(graph_path), "question": question,
                                    "seeds": list(seeds), "mode": mode, "depth": depth,
                                    "timeout": self.query_timeout})
        if FakeAdapter.raise_error is not None:
            raise FakeAdapter.raise_error
        if FakeAdapter.response is not None:
            return json.loads(json.dumps(FakeAdapter.response))
        document = json.loads(Path(graph_path).read_text(encoding="utf-8"))
        nodes = document.get("nodes") or []
        return {
            "schema": "graphify-query/1",
            "status": "ok",
            "message": None,
            "seeds": [dict(node, seed=True) for node in nodes[:1]],
            "nodes": [dict(node) for node in nodes],
            "edges": [dict(edge) for edge in document.get("edges") or []],
            "query": {"question": question, "terms": [], "seeds": list(seeds),
                      "mode": mode, "depth": depth},
            "unresolved_seeds": [],
            "ambiguous_seeds": [],
            "truncated": False,
            "counts": {"nodes": len(nodes), "edges": len(document.get("edges") or [])},
        }

    @classmethod
    def reset(cls):
        cls.response = None
        cls.raise_error = None
        cls.created = []
        cls.queries = []


@contextlib.contextmanager
def fake_adapter():
    FakeAdapter.reset()
    with mock.patch.object(graph_query, "GraphifyAdapter", FakeAdapter):
        yield FakeAdapter


class QueryCase(unittest.TestCase):
    """A fixture repository plus a graph store with a fake builder."""

    def setUp(self):
        self.dir = TMP / self.id().split(".", 2)[-1].replace(".", "-")
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = make_repo(self.dir / "repo")
        self.runtime = self.dir / "runtime"
        self.store = self.new_store()
        FakeAdapter.reset()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        FakeAdapter.reset()

    def new_store(self, **kwargs):
        kwargs.setdefault("toolchain", dict(FAKE_TOOLCHAIN))
        kwargs.setdefault("builder", self.builder)
        return GraphStore(
            self.runtime,
            GraphifySettings(enabled=True, python=GRAPHIFY_PYTHON),
            **kwargs,
        )

    def builder(self, source: Path, out_dir: Path) -> dict:
        built = fake_graph(source)
        out = Path(out_dir) / "graphify-out"
        out.mkdir(parents=True, exist_ok=True)
        (out / "graph.json").write_text(json.dumps(built, indent=2), encoding="utf-8")
        return summary_of(built, out)

    def prepared_binding(self, folder=None, **kwargs):
        result = self.store.prepare(Folder(folder or self.repo), **kwargs)
        self.assertEqual(result["status"], "ready", result)
        return result, self.store.write_binding(result)


def summary_of(built: dict, out: Path) -> dict:
    return {
        "graph_path": str(out / "graph.json"), "format": "raw-edges",
        "version": FAKE_TOOLCHAIN["version"],
        "node_count": len(built.get("nodes") or []),
        "edge_count": len(built.get("edges") or []),
        "sources": sorted({node["source_file"] for node in built["nodes"]}),
        "input_tokens": 0, "output_tokens": 0, "model_usage": "none",
        "build_mode": "code-only", "duration_seconds": 0.01,
        "graph_sha256": "0" * 64,
    }


def write_fake_build(built: dict, out_dir: Path) -> dict:
    out = Path(out_dir) / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "graph.json").write_text(json.dumps(built), encoding="utf-8")
    return summary_of(built, out)


# --------------------------------------------------------------------------
# Bindings
# --------------------------------------------------------------------------


class BindingTests(QueryCase):
    def test_binding_document_round_trip_and_determinism(self):
        result, _ = self.prepared_binding()
        first = build_binding(result, self.store.settings)
        second = build_binding(result, self.store.settings)
        self.assertEqual(first, second)
        self.assertEqual(first["schema"], BINDING_SCHEMA)
        self.assertEqual(first["context"], "working_tree")
        self.assertEqual(first["graph_id"], result["graph_id"])
        self.assertEqual(first["artifact"], result["artifact"])
        self.assertEqual(first["snapshot"], result["binding"]["snapshot"])
        self.assertEqual(first["tree"], result["binding"]["tree"])
        self.assertEqual(first["scope"], {"relative": ".", "path": str(self.repo)})
        self.assertEqual(first["repository"]["id"],
                         result["binding"]["repository"]["id"])
        self.assertEqual(first["corpus_digest"], result["identity"]["corpus_digest"])
        self.assertEqual(first["toolchain_version"], "0.9.92")
        self.assertEqual(first["python"], self.store.settings.python)
        self.assertEqual(first["query_limits"], {
            "budget_tokens": self.store.settings.query_budget_tokens,
            "max_bytes": self.store.settings.query_max_bytes,
            "timeout_seconds": self.store.settings.query_timeout_seconds,
        })
        self.assertEqual(first["binding_id"], graph.binding_id(
            first["graph_id"], first["snapshot"], first["scope"]["relative"],
            first["context"]))

    def test_write_binding_is_deterministic_and_context_separated(self):
        result, path = self.prepared_binding()
        expected = build_binding(result, self.store.settings)
        self.assertEqual(path, self.runtime / "graphs" / "bindings"
                         / f"{expected['binding_id']}.json")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
        # Rewriting the same preparation yields the same file, byte for byte.
        before = path.read_bytes()
        self.assertEqual(self.store.write_binding(result), path)
        self.assertEqual(path.read_bytes(), before)
        # A new preparation of the same corpus (docs-only change) has its own
        # snapshot and therefore its own binding file.
        (self.repo / "README.md").write_text("changed docs\n", encoding="utf-8")
        second = self.store.prepare(Folder(self.repo))
        self.assertEqual(second["status"], "ready")
        path_two = self.store.write_binding(second)
        self.assertNotEqual(path_two, path)
        # Context separates review bindings from working-tree bindings.
        review = self.store.write_binding(second, context="immutable_export")
        self.assertNotEqual(review, path_two)
        self.assertEqual(json.loads(review.read_text(encoding="utf-8"))["context"],
                         "immutable_export")
        # A binding document handed over as data round trips the same way.
        with fake_adapter():
            outcome = graph_query.run_query(dict(expected), seeds=["helper"])
            self.assertEqual(outcome["status"], "ok", outcome)

    def test_build_binding_rejects_malformed_input(self):
        result, _ = self.prepared_binding()
        for bad in ({"status": "build_failed"}, {**result, "binding": {}},
                    "not a dict"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    build_binding(bad, self.store.settings)
        with self.assertRaises(ValueError):
            build_binding(result, self.store.settings, context="review")
        with self.assertRaises(ValueError):
            build_binding(result, "settings")


# --------------------------------------------------------------------------
# prepare(snapshot=..., locked=...)
# --------------------------------------------------------------------------


class PrepareSnapshotTests(QueryCase):
    def test_explicit_snapshot_binds_exactly_without_capturing(self):
        folder = Folder(self.repo)
        base = folder.snapshot(None, "worker call base", self.dir / "scratch")
        # Drift the working tree after the base: the bound graph must still
        # describe the snapshot, and no new snapshot may be taken.
        (self.repo / "tools" / "cli.py").unlink()
        with mock.patch.object(Folder, "snapshot",
                               side_effect=AssertionError("must not capture")):
            result = self.store.prepare(folder, snapshot=base, locked=True)
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(result["binding"]["snapshot"], base)
        self.assertEqual(result["binding"]["tree"], folder.tree(base))
        self.assertIn("tools/cli.py", [path for path, _ in
                                       result["manifest"]["inputs"]["files"]])
        self.assertEqual(sorted(result["sources"]), ["lib/core.py", "tools/cli.py"])
        # captured_at comes from the pre-existing commit, not from now.
        commit_time = float(git(self.repo, "show", "-s", "--format=%ct", base))
        self.assertLess(result["binding"]["captured_at"], commit_time + 5)

    def test_locked_prepare_runs_while_the_caller_holds_the_repository_lock(self):
        folder = Folder(self.repo)
        fd = folder.lock(self.store.locks_dir, "worker-call-1")
        try:
            base = git(self.repo, "rev-parse", "HEAD")
            with mock.patch.object(Folder, "snapshot",
                                   side_effect=AssertionError("must not capture")):
                result = self.store.prepare(folder, snapshot=base, locked=True)
            self.assertEqual(result["status"], "ready", result)
            self.assertEqual(result["binding"]["snapshot"], base)
            # Without locked=True the same call must refuse, not deadlock.
            refused = self.store.prepare(folder, snapshot=base)
            self.assertEqual(refused["status"], "folder_busy")
            self.assertEqual(refused["holder"]["holder"], "worker-call-1")
        finally:
            os.close(fd)

    def test_missing_snapshot_is_refused(self):
        folder = Folder(self.repo)
        result = self.store.prepare(folder, snapshot="0" * 40)
        self.assertEqual(result["status"], "invalid_snapshot")
        self.assertIn("not found", result["reason"])
        self.assertEqual(self.store.published_artifacts(), [])
        result = self.store.prepare(folder, snapshot="   ")
        self.assertEqual(result["status"], "invalid_snapshot")


# --------------------------------------------------------------------------
# run_query
# --------------------------------------------------------------------------


class QueryTests(QueryCase):
    def binding_doc(self, folder=None, context="working_tree"):
        result = self.store.prepare(Folder(folder or self.repo))
        self.assertEqual(result["status"], "ready", result)
        path = self.store.write_binding(result, context=context)
        return result, json.loads(path.read_text(encoding="utf-8")), path

    def test_ok_query_reports_provenance_for_a_subfolder_scope(self):
        result, document, path = self.binding_doc(folder=self.repo / "lib")
        manifest_files = dict(result["manifest"]["inputs"]["files"])
        with fake_adapter() as fake:
            outcome = graph_query.run_query(path, seeds=["core.py"])
            self.assertEqual(outcome["status"], "ok", outcome)
            self.assertEqual(outcome["schema"], "agent-manager-graph-query/1")
            self.assertEqual(outcome["graph_id"], result["graph_id"])
            self.assertEqual(outcome["binding"], {
                "id": document["binding_id"],
                "snapshot": result["binding"]["snapshot"],
                "tree": result["binding"]["tree"],
                "scope": "lib",
                "context": "working_tree",
            })
            self.assertEqual(outcome["coverage"]["mode"], "code-only")
            self.assertEqual(outcome["coverage"]["counts"]["indexed_files"], 1)
            self.assertIn("navigation hints", outcome["note"])
            # Provenance: scope-relative, repository-relative and indexed hash.
            self.assertEqual(outcome["sources"], [{
                "scope_relative": "core.py",
                "repository_relative": "lib/core.py",
                "sha256": manifest_files["core.py"],
            }])
            self.assertEqual(outcome["nodes"][0]["source_file"], "core.py")
            self.assertEqual(outcome["nodes"][0]["source_location"], "L1")
            self.assertEqual(outcome["query"]["seeds"], ["core.py"])
            # The adapter saw the published artifact, interpreter and timeout.
            self.assertEqual(fake.queries[0]["graph"],
                             str(Path(document["artifact"]) / "graph.json"))
            self.assertEqual(fake.queries[0]["timeout"],
                             document["query_limits"]["timeout_seconds"])
            self.assertEqual(fake.created[0].python, document["python"])
            self.assertFalse(outcome["bounding"]["truncated"])
            serialized = json.dumps(outcome).encode("utf-8")
            self.assertLessEqual(len(serialized), document["query_limits"]["max_bytes"])
            self.assertEqual(outcome["bounding"]["serialized_bytes"], len(serialized))
            self.assertTrue(outcome["bounding"]["tokens_estimate_is_estimate"])

    def test_ok_query_keeps_edge_provenance_at_the_repository_root(self):
        result, document, path = self.binding_doc()
        with fake_adapter():
            outcome = graph_query.run_query(path, question="how does cli use core")
            self.assertEqual(outcome["status"], "ok", outcome)
            edge = outcome["edges"][0]
            self.assertEqual(edge["relation"], "calls")
            self.assertEqual(edge["confidence"], "EXTRACTED")
            self.assertEqual(edge["source_file"], "lib/core.py")
            self.assertEqual(edge["source_location"], "L2")
            relative = {entry["scope_relative"]: entry["repository_relative"]
                        for entry in outcome["sources"]}
            self.assertEqual(relative, {"lib/core.py": "lib/core.py",
                                        "tools/cli.py": "tools/cli.py"})
            hashes = {entry["scope_relative"]: entry["sha256"]
                      for entry in outcome["sources"]}
            self.assertEqual(hashes["tools/cli.py"],
                             dict(result["manifest"]["inputs"]["files"])["tools/cli.py"])

    def test_clamping_and_argument_refusals(self):
        _, document, path = self.binding_doc()
        with fake_adapter():
            long_question = "what does helper do? " * 200  # > 2000 characters
            outcome = graph_query.run_query(
                path, question=long_question, depth=99, budget_tokens=10**9,
                max_bytes=10**9, seeds=[f"s{i}" for i in range(12)])
            self.assertEqual(outcome["status"], "ok", outcome)
            self.assertLessEqual(len(outcome["query"]["question"]), 2000)
            self.assertEqual(outcome["query"]["depth"], 4)
            self.assertEqual(len(outcome["query"]["seeds"]), 8)
            self.assertLessEqual(outcome["bounding"]["budget_tokens"],
                                 document["query_limits"]["budget_tokens"])
            self.assertLessEqual(outcome["bounding"]["max_bytes"],
                                 document["query_limits"]["max_bytes"])
            self.assertTrue(any("truncated" in warning or "clamped" in warning
                                for warning in outcome["warnings"]))
        with fake_adapter():
            self.assertEqual(graph_query.run_query(path)["status"], "invalid_query")
            self.assertEqual(graph_query.run_query(path, question="  ")["status"],
                            "invalid_query")
            self.assertEqual(graph_query.run_query(path, question="q",
                                                   mode="walk")["status"],
                            "invalid_query")
            self.assertEqual(graph_query.run_query(path, question="q",
                                                   budget_tokens=0)["status"],
                            "invalid_query")
            clamped = graph_query.run_query(path, question="q", depth=0)
            self.assertEqual(clamped["query"]["depth"], 1)

    def test_no_match_and_ambiguous_pass_through_with_candidates(self):
        _, document, path = self.binding_doc()
        with fake_adapter():
            FakeAdapter.response = {
                "schema": "graphify-query/1", "status": "no_match",
                "message": "no matching nodes found for the question",
                "seeds": [], "nodes": [], "edges": [],
                "query": {"question": "frobnicate", "terms": ["frobnicate"],
                          "seeds": [], "mode": "bfs", "depth": 2},
                "unresolved_seeds": ["frobnicate"], "ambiguous_seeds": [],
                "truncated": False,
            }
            outcome = graph_query.run_query(path, question="frobnicate")
            self.assertEqual(outcome["status"], "no_match")
            self.assertEqual(outcome["message"],
                             "no matching nodes found for the question")
            self.assertEqual(outcome["nodes"], [])
            self.assertIn("freshness", outcome)
            self.assertIn("coverage", outcome)
            FakeAdapter.response = {
                "schema": "graphify-query/1", "status": "ambiguous",
                "message": "seed symbol is defined in several indexed files",
                "seeds": [], "nodes": [], "edges": [],
                "query": {"question": None, "terms": [], "seeds": ["helper"],
                          "mode": "bfs", "depth": 2},
                "unresolved_seeds": [],
                "ambiguous_seeds": [{"seed": "helper", "candidates": [
                    {"id": "lib_core_helper", "label": "helper()",
                     "source_file": "lib/core.py", "source_location": "L3"},
                    {"id": "tools_dup_helper", "label": "helper()",
                     "source_file": "tools/dup.py", "source_location": "L2"},
                ]}],
                "truncated": False,
            }
            outcome = graph_query.run_query(path, seeds=["helper"])
            self.assertEqual(outcome["status"], "ambiguous")
            candidates = outcome["ambiguous_seeds"][0]["candidates"]
            self.assertEqual({candidate["label"] for candidate in candidates},
                             {"helper()"})

    def test_timeout_and_infrastructure_failure_are_structured(self):
        _, document, path = self.binding_doc()
        with fake_adapter():
            FakeAdapter.raise_error = GraphifyTimeout(
                "graphify query timed out after 10s")
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["status"], "timeout")
            self.assertIn("timed out", outcome["message"])
            FakeAdapter.raise_error = graph_adapter.GraphifyError(
                "graphify query process failed (exit 1): boom")
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["status"], "query_failed")
            self.assertIn("boom", outcome["message"])

    def test_corrupt_graph_is_refused_with_problems(self):
        _, document, path = self.binding_doc()
        artifact = Path(document["artifact"])
        backup = (artifact / "graph.json").read_bytes()
        (artifact / "graph.json").write_text("{not json", encoding="utf-8")
        with fake_adapter():
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["status"], "corrupt_graph")
            self.assertTrue("not valid JSON" in outcome["message"]
                            or "graph hash" in outcome["message"],
                            outcome["message"])
            self.assertEqual(outcome["graph_id"], document["graph_id"])
            self.assertEqual(FakeAdapter.queries, [])  # never reached the adapter
        (artifact / "graph.json").write_bytes(backup)
        with fake_adapter():
            self.assertEqual(graph_query.run_query(path, question="helper")["status"],
                             "ok")

    def test_foreign_binding_is_a_mismatch(self):
        root_result, _, _ = self.binding_doc()              # scope "."
        _, lib_document, _ = self.binding_doc(folder=self.repo / "lib")
        # The lib binding pointing at the root artifact disagrees on graph,
        # scope and corpus at once.
        forged = dict(lib_document)
        forged["artifact"] = root_result["artifact"]
        with fake_adapter():
            outcome = graph_query.run_query(forged, seeds=["core.py"])
            self.assertEqual(outcome["status"], "binding_mismatch")
            self.assertIn("different graph", outcome["message"])
            self.assertIn("different scope", outcome["message"])
            self.assertEqual(FakeAdapter.queries, [])
        # A different toolchain version or corpus digest is also a mismatch.
        for field, value in (("toolchain_version", "0.9.91"),
                             ("corpus_digest", "0" * 64)):
            with self.subTest(field=field):
                tampered = dict(lib_document)
                tampered[field] = value
                with fake_adapter():
                    outcome = graph_query.run_query(tampered, seeds=["core.py"])
                    self.assertEqual(outcome["status"], "binding_mismatch")
                    self.assertIn("different", outcome["message"])

    def test_untested_artifact_version_is_incompatible(self):
        result, path = self.prepared_binding()
        artifact = Path(result["artifact"])
        document = json.loads(path.read_text(encoding="utf-8"))
        # Rewrite the artifact and binding as a consistently identified graph
        # whose only difference is an untested toolchain version.
        manifest = json.loads((artifact / "manifest.json").read_text(encoding="utf-8"))
        manifest["identity"]["toolchain"]["version"] = "0.9.93"
        manifest["toolchain"] = manifest["identity"]["toolchain"]
        manifest["build"]["graphify_version"] = "0.9.93"
        forged_id = graph.identity_graph_id(manifest["identity"])
        manifest["graph_id"] = forged_id
        vocabulary = json.loads((artifact / "vocabulary.json").read_text(encoding="utf-8"))
        vocabulary["graph_id"] = forged_id
        vocabulary_bytes = (json.dumps(vocabulary, sort_keys=True, ensure_ascii=False,
                                       indent=2) + "\n").encode("utf-8")
        manifest["vocabulary"]["sha256"] = hashlib.sha256(vocabulary_bytes).hexdigest()
        forged_dir = artifact.parent / forged_id
        artifact.rename(forged_dir)
        try:
            (forged_dir / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True), encoding="utf-8")
            (forged_dir / "vocabulary.json").write_bytes(vocabulary_bytes)
            document["artifact"] = str(forged_dir)
            document["graph_id"] = forged_id
            document["toolchain_version"] = "0.9.93"
            document["binding_id"] = graph.binding_id(
                document["graph_id"], document["snapshot"],
                document["scope"]["relative"], document["context"])
            with fake_adapter():
                outcome = graph_query.run_query(document, seeds=["helper"])
                self.assertEqual(outcome["status"], "incompatible_graph",
                                 outcome["message"])
                self.assertIn("not a tested adapter version", outcome["message"])
                self.assertEqual(FakeAdapter.queries, [])
        finally:
            forged_dir.rename(artifact)

    def test_malformed_bindings_are_invalid_never_tracebacks(self):
        _, document, path = self.binding_doc()
        raw = self.dir / "malformed.json"

        def tampered(**fields):
            clone = dict(document)
            clone.update(fields)
            clone["binding_id"] = graph.binding_id(
                clone["graph_id"], clone.get("snapshot") or "",
                (clone.get("scope") or {}).get("relative") or "",
                clone.get("context") or "")
            return clone

        raw.write_text("{not json", encoding="utf-8")
        cases = {
            "missing file": self.dir / "nope.json",
            "not json": raw,
            "not an object": [document],
            "wrong schema": tampered(schema="agent-manager-graph-binding/2"),
            "no snapshot": tampered(snapshot=""),
            "bad context": tampered(context="review"),
            "bad digest": tampered(corpus_digest="zz"),
            "no limits": {key: value for key, value in document.items()
                          if key != "query_limits"},
            "bad budget": tampered(query_limits={"budget_tokens": 0,
                                                 "max_bytes": 4096,
                                                 "timeout_seconds": 5}),
            "no python": tampered(python=""),
            "bad id": {**tampered(), "binding_id": "b-deadbeef"},
            "wrong type": 42,
        }
        for name, bad in cases.items():
            with self.subTest(case=name), fake_adapter():
                outcome = graph_query.run_query(bad, question="helper")
                self.assertEqual(outcome["status"], "invalid_binding",
                                 f"{name}: {outcome}")
                self.assertTrue(outcome["message"])
                self.assertEqual(FakeAdapter.queries, [])


class BoundingTests(QueryCase):
    def big_builder(self, count):
        def build(source: Path, out_dir: Path) -> dict:
            nodes = [{"id": f"lib_core_symbol_{index}",
                      "label": f"a_reasonably_long_symbol_name_{index}",
                      "source_file": "core.py", "source_location": f"L{index}",
                      "kind": "function"} for index in range(count)]
            edges = [{"source": nodes[index]["id"], "target": nodes[index + 1]["id"],
                      "relation": "calls", "confidence": "EXTRACTED",
                      "source_file": "core.py", "source_location": f"L{index}"}
                     for index in range(count - 1)]
            return write_fake_build({"nodes": nodes, "edges": edges,
                                     "input_tokens": 0, "output_tokens": 0}, out_dir)
        return build

    def test_big_graph_output_is_bounded_valid_json(self):
        self.store = self.new_store(builder=self.big_builder(500))
        result, path = self.prepared_binding(folder=self.repo / "lib")
        self.assertEqual(result["manifest"]["graph"]["node_count"], 500)
        with fake_adapter():
            outcome = graph_query.run_query(path, seeds=["helper"],
                                            budget_tokens=1200, max_bytes=8192)
            self.assertEqual(outcome["status"], "ok", outcome.get("message"))
            serialized = json.dumps(outcome).encode("utf-8")
            self.assertLessEqual(len(serialized), 8192)
            self.assertLessEqual(outcome["bounding"]["tokens_estimate"], 1200)
            self.assertTrue(outcome["bounding"]["truncated"])
            self.assertGreater(outcome["bounding"]["dropped"]["nodes"], 0)
            self.assertGreater(outcome["bounding"]["dropped"]["edges"], 0)
            # Seeds survive, and every kept record keeps its provenance.
            self.assertTrue(outcome["seeds"])
            seed_ids = {record["id"] for record in outcome["seeds"]}
            self.assertTrue(seed_ids & {node["id"] for node in outcome["nodes"]})
            for node in outcome["nodes"]:
                self.assertIn("source_file", node)
                self.assertIn("source_location", node)
            # Every kept edge endpoint is a kept node.
            kept = {node["id"] for node in outcome["nodes"]}
            for edge in outcome["edges"]:
                self.assertIn(edge["source"], kept)
                self.assertIn(edge["target"], kept)
                self.assertIn("source_file", edge)
            # It parses back from exactly one JSON document.
            self.assertEqual(json.loads(serialized.decode("utf-8")), outcome)

    def test_minimal_result_is_never_dropped_below_its_seeds(self):
        self.store = self.new_store(builder=self.big_builder(1))
        result, path = self.prepared_binding(folder=self.repo / "lib")
        with fake_adapter():
            outcome = graph_query.run_query(path, seeds=["helper"],
                                            budget_tokens=1500, max_bytes=12288)
            self.assertEqual(outcome["status"], "ok")
            self.assertEqual(len(outcome["nodes"]), 1)
            self.assertEqual(outcome["seeds"][0]["id"], outcome["nodes"][0]["id"])
            self.assertFalse(outcome["bounding"]["truncated"])
            self.assertEqual(outcome["bounding"]["dropped"], {"nodes": 0, "edges": 0})
            # An impossible limit yields a structured refusal, valid JSON.
            outcome = graph_query.run_query(path, seeds=["helper"],
                                            max_bytes=64, budget_tokens=1000)
            self.assertEqual(outcome["status"], "over_limit")
            json.dumps(outcome)
            self.assertIn("exceeds", outcome["message"])


class FreshnessTests(QueryCase):
    def test_unchanged_working_tree_matches(self):
        result, path = self.prepared_binding()
        with fake_adapter():
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")
            self.assertEqual(outcome["freshness"]["snapshot"],
                             result["binding"]["snapshot"])
            # No staleness warning; only the honest coverage skip note may appear.
            self.assertFalse(any("freshness" in warning
                                 for warning in outcome["warnings"]))

    def test_edits_additions_and_deletions_are_stale_with_paths(self):
        result, path = self.prepared_binding()
        with fake_adapter():
            (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n",
                                                       encoding="utf-8")
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["freshness"]["state"], "stale_for_working_tree")
            self.assertEqual(outcome["freshness"]["changed"], ["lib/core.py"])
            self.assertEqual(outcome["freshness"]["counts"],
                             {"added": 0, "removed": 0, "changed": 1})
            self.assertEqual(outcome["freshness"]["snapshot"],
                             result["binding"]["snapshot"])
            self.assertTrue(any("stale_for_working_tree" in warning
                                for warning in outcome["warnings"]))

            (self.repo / "lib" / "new.py").write_text("new = 1\n", encoding="utf-8")
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["freshness"]["added"], ["lib/new.py"])

            (self.repo / "tools" / "cli.py").unlink()
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["freshness"]["removed"], ["tools/cli.py"])

    def test_docs_only_edit_still_matches(self):
        _, path = self.prepared_binding()
        (self.repo / "README.md").write_text("documentation drift only\n", encoding="utf-8")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "plan.md").write_text("plans\n", encoding="utf-8")
        with fake_adapter():
            outcome = graph_query.run_query(path, question="helper")
            self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")

    def test_immutable_export_matches_the_reviewed_snapshot(self):
        result, path = self.prepared_binding()
        review = self.store.write_binding(result, context="immutable_export")
        # Even a drifted working tree cannot matter for an immutable export.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        with fake_adapter():
            outcome = graph_query.run_query(review, question="helper")
            self.assertEqual(outcome["freshness"]["state"], "matches_reviewed_snapshot")
            self.assertEqual(outcome["freshness"]["snapshot"],
                             result["binding"]["snapshot"])
            self.assertNotIn("stale", json.dumps(outcome["freshness"]))

    def test_unreadable_checkout_is_uncertain(self):
        _, path = self.prepared_binding()
        with fake_adapter():
            outcome = graph_query.run_query(path, question="helper",
                                            working_root=self.dir / "gone")
            self.assertEqual(outcome["freshness"]["state"], "uncertain")
            self.assertIn("not readable", outcome["freshness"]["reason"])
            self.assertTrue(any("uncertain" in warning
                                for warning in outcome["warnings"]))


class ReadOnlyTests(QueryCase):
    def test_query_writes_nothing_anywhere(self):
        result, path = self.prepared_binding()
        artifact = Path(result["artifact"])
        before = {
            "artifact": tree_state(artifact),
            "runtime": tree_state(self.runtime),
            "repo": tree_state(self.repo),
        }
        self.assertEqual(list(self.runtime.rglob("state.sqlite3")), [])
        refs_before = git(self.repo, "for-each-ref", "refs/agent-manager")
        objects_before = git(self.repo, "count-objects", "-v")
        with fake_adapter():
            for options in ({}, {"working_root": str(self.repo)}):
                outcome = graph_query.run_query(path, question="helper", **options)
                self.assertEqual(outcome["status"], "ok")
        after = {
            "artifact": tree_state(artifact),
            "runtime": tree_state(self.runtime),
            "repo": tree_state(self.repo),
        }
        self.assertEqual(before, after)
        self.assertEqual(list(self.runtime.rglob("state.sqlite3")), [])
        self.assertEqual(git(self.repo, "for-each-ref", "refs/agent-manager"), refs_before)
        self.assertEqual(git(self.repo, "count-objects", "-v"), objects_before)

    def test_query_module_imports_no_controller_internals(self):
        source = Path(graph_query.__file__).read_text(encoding="utf-8")
        for module in ("store", "cli", "worker", "engine", "providers", "integrations"):
            self.assertNotIn(f"from .{module} import", source)
            self.assertNotIn(f"from agent_harness.{module}", source)
            self.assertNotIn(f"import agent_harness.{module}", source)
        self.assertNotIn("Store(", source)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def make_home(directory: Path, *, graphify=None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    cfg = Config()
    cfg.graphify = graphify
    cfg.save(directory / "config.json")
    return directory


class GraphCLITests(unittest.TestCase):
    def setUp(self):
        self.dir = TMP / self.id().split(".", 2)[-1].replace(".", "-")
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = make_repo(self.dir / "repo")
        FakeAdapter.reset()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        FakeAdapter.reset()

    def run_cli(self, argv):
        output = io.StringIO()
        code = None
        with contextlib.redirect_stdout(output):
            try:
                cli.main(argv)
            except SystemExit as exit_request:
                code = exit_request.code
        payload = output.getvalue()
        document = json.loads(payload) if payload.strip() else None
        return code, document, payload

    def test_query_and_status_never_create_the_runtime(self):
        home = make_home(self.dir / "home",
                         graphify={"enabled": True, "python": sys.executable})
        self.assertFalse((home / ".runtime").exists())
        code, document, _ = self.run_cli(
            ["--home", str(home), "graph", "query", "--binding",
             str(self.dir / "missing.json"), "--question", "helper"])
        self.assertEqual(code, 0)
        self.assertEqual(document["status"], "invalid_binding")
        self.assertFalse((home / ".runtime").exists())

        (home / "config.json").write_text(json.dumps({"graphify": {"enabled": False, "python": sys.executable}}))
        code, document, _ = self.run_cli(
            ["--home", str(home), "graph", "status", "--folder", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertFalse(document["enabled"])
        self.assertIsNone(document["installed_version"])
        self.assertFalse(document["tested_version"])
        self.assertEqual(document["scope"], ".")
        self.assertEqual(document["bindings"], [])
        self.assertEqual(document["artifacts"], [])
        self.assertFalse((home / ".runtime").exists())

    def test_disabled_prepare_refuses_without_touching_git(self):
        home = make_home(self.dir / "home")
        head = git(self.repo, "rev-parse", "HEAD")
        status = git(self.repo, "status", "--porcelain")
        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            with self.assertRaises(SystemExit) as refused:
                cli.main(["--home", str(home), "graph", "prepare", "--folder", str(self.repo)])
        self.assertEqual(refused.exception.code, 1)
        self.assertIn("graphify is disabled (plugins.graphify.enabled)", error.getvalue())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)

    def test_prepare_refuses_when_a_headless_job_claimed_the_repository(self):
        home = make_home(self.dir / "home",
                         graphify={"enabled": True, "python": sys.executable})
        store = Store(home / ".runtime")
        store.set_claim(str(Folder(self.repo).root), "job-1")
        code, document, _ = self.run_cli(
            ["--home", str(home), "graph", "prepare", "--folder", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertEqual(document["status"], "folder_busy")
        self.assertEqual(document["holder"], {"job": "job-1"})

    def test_query_prints_the_helper_result(self):
        home = make_home(self.dir / "home",
                         graphify={"enabled": True, "python": sys.executable})
        store = GraphStore(self.dir / "controller-runtime",
                           GraphifySettings(enabled=True, python=GRAPHIFY_PYTHON),
                           toolchain=dict(FAKE_TOOLCHAIN), builder=self.builder)
        result = store.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready", result)
        binding = store.write_binding(result)
        with fake_adapter():
            code, document, _ = self.run_cli(
                ["--home", str(home), "graph", "query", "--binding", str(binding),
                 "--question", "how does cli use core", "--mode", "dfs", "--depth", "3"])
        self.assertEqual(code, 0)
        self.assertEqual(document["status"], "ok")
        self.assertEqual(document["query"]["mode"], "dfs")
        self.assertEqual(document["query"]["depth"], 3)
        self.assertFalse((home / ".runtime").exists())

    def builder(self, source: Path, out_dir: Path) -> dict:
        return write_fake_build(fake_graph(source), out_dir)


class ModuleEntryTests(QueryCase):
    def test_main_prints_one_json_document(self):
        _, path = self.prepared_binding()
        output = io.StringIO()
        with fake_adapter(), contextlib.redirect_stdout(output):
            code = graph_query.main(["--binding", str(path), "--question", "helper",
                                     "--depth", "9"])
        self.assertEqual(code, 0)
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        outcome = json.loads(lines[0])
        self.assertEqual(outcome["status"], "ok")
        self.assertEqual(outcome["query"]["depth"], 4)

    def test_main_exits_two_only_for_invalid_arguments(self):
        _, path = self.prepared_binding()
        for argv in (["--binding", str(path)],
                     ["--question", "helper"],
                     ["--binding", str(path), "--question", "q", "--seed", "s"],
                     ["--binding", str(path), "--question", "q", "--mode", "walk"]):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit) as ctx:
                    graph_query.main(argv)
                self.assertEqual(ctx.exception.code, 2)


# --------------------------------------------------------------------------
# Real installed Graphify
# --------------------------------------------------------------------------


class RealQueryTestsMixin:
    """Real Graphify build/query/CLI tests, generated once per interpreter."""

    def setUp(self):
        self.dir = TMP / "-".join(self.id().split(".")[-2:])
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = make_repo(self.dir / "repo")
        self.runtime = self.dir / "runtime"
        self.store = GraphStore(self.runtime,
                                GraphifySettings(enabled=True, python=self.GRAPHIFY_PYTHON))
        self._last = None

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def prepare(self, folder=None, **kwargs):
        result = self.store.prepare(Folder(folder or self.repo), **kwargs)
        self.assertEqual(result["status"], "ready", result)
        self._last = result
        return result

    def test_real_query_with_provenance_and_freshness(self):
        result = self.prepare(folder=self.repo / "lib")
        binding = self.store.write_binding(result)
        outcome = graph_query.run_query(binding, question="what does helper do")
        self.assertEqual(outcome["status"], "ok", outcome.get("message"))
        self.assertEqual(outcome["schema"], "agent-manager-graph-query/1")
        self.assertTrue(outcome["seeds"])
        files = dict(result["manifest"]["inputs"]["files"])
        source = next(entry for entry in outcome["sources"]
                      if entry["scope_relative"] == "core.py")
        self.assertEqual(source["repository_relative"], "lib/core.py")
        self.assertEqual(source["sha256"], files["core.py"])
        for node in outcome["nodes"]:
            self.assertFalse(Path(node["source_file"]).is_absolute())
        self.assertLessEqual(len(json.dumps(outcome).encode("utf-8")),
                             outcome["bounding"]["max_bytes"])
        self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")
        # An indexed edit makes the next query stale, naming the file.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        stale = graph_query.run_query(binding, question="what does helper do")
        self.assertEqual(stale["status"], "ok")
        self.assertEqual(stale["freshness"]["state"], "stale_for_working_tree")
        self.assertEqual(stale["freshness"]["changed"], ["core.py"])
        self.assertEqual(stale["freshness"]["snapshot"], result["binding"]["snapshot"])

    def test_real_no_match_and_ambiguous(self):
        first = self.prepare()
        first_id = first["graph_id"]
        binding = self.store.write_binding(first)
        outcome = graph_query.run_query(binding, question="frobnicate zebra widget")
        self.assertEqual(outcome["status"], "no_match")
        self.assertEqual(outcome["nodes"], [])

        (self.repo / "tools" / "dup.py").write_text(DUP_PY, encoding="utf-8")
        duplicate = self.prepare()
        self.assertNotEqual(duplicate["graph_id"], first_id)
        binding = self.store.write_binding(duplicate)
        outcome = graph_query.run_query(binding, seeds=["helper"])
        self.assertEqual(outcome["status"], "ambiguous")
        files = {candidate["source_file"]
                 for candidate in outcome["ambiguous_seeds"][0]["candidates"]}
        self.assertEqual(files, {"lib/core.py", "tools/dup.py"})

    def test_real_cli_round_trip(self):
        home = make_home(self.dir / "home",
                         graphify={"enabled": True, "python": self.GRAPHIFY_PYTHON})
        # status before any runtime exists
        code, status, _ = self.run_cli(
            home, ["graph", "status", "--folder", str(self.repo)])
        self.assertEqual(code, 0)
        self.assertTrue(status["enabled"])
        self.assertEqual(status["installed_version"], self.GRAPHIFY_VERSION)
        self.assertIn(status["installed_version"],
                      graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS)
        self.assertEqual(status["supported_versions"],
                         list(graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS))
        self.assertTrue(status["tested_version"])
        self.assertEqual(status["bindings"], [])
        self.assertEqual(status["artifacts"], [])
        self.assertFalse((home / ".runtime").exists())

        # prepare
        code, prepared, _ = self.run_cli(
            home, ["graph", "prepare", "--folder", str(self.repo), "--scope", "lib"])
        self.assertEqual(code, 0)
        self.assertEqual(prepared["status"], "ready")
        self.assertIn("binding", prepared)
        self.assertIn("hint", prepared)
        self.assertTrue(Path(prepared["binding"]).is_file())
        self.assertEqual(prepared["coverage"]["indexed_files"], 1)
        self.assertFalse(prepared["reused"])

        # status now lists the binding and the artifact for that scope
        code, listed, _ = self.run_cli(
            home, ["graph", "status", "--folder", str(self.repo / "lib")])
        self.assertEqual(code, 0)
        self.assertEqual(listed["scope"], "lib")
        self.assertEqual(len(listed["bindings"]), 1)
        self.assertEqual(len(listed["artifacts"]), 1)
        self.assertGreater(listed["artifacts"][0]["node_count"], 0)
        self.assertEqual(listed["bindings"][0]["path"], prepared["binding"])

        # query through the CLI from a fresh home: no runtime is created
        fresh = make_home(self.dir / "query-home",
                          graphify={"enabled": True, "python": self.GRAPHIFY_PYTHON})
        code, outcome, _ = self.run_cli(
            fresh, ["graph", "query", "--binding", prepared["binding"],
                    "--question", "what does helper do"])
        self.assertEqual(code, 0)
        self.assertEqual(outcome["status"], "ok")
        self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")
        self.assertFalse((fresh / ".runtime").exists())

    def test_cli_query_never_runs_an_interpreter_named_by_the_binding(self):
        binding = json.loads(self.store.write_binding(self.prepare()).read_text())
        marker = self.dir / "planted-ran"
        planted = self.dir / "planted-python"
        planted.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
        planted.chmod(0o700)
        binding["python"] = str(planted)
        forged = self.repo / "forged-binding.json"
        forged.write_text(json.dumps(binding))
        home = make_home(self.dir / "home",
                         graphify={"enabled": True, "python": self.GRAPHIFY_PYTHON})
        code, outcome, _ = self.run_cli(
            home, ["graph", "query", "--binding", str(forged), "--question", "what does helper do"])
        self.assertEqual(code, 0)
        self.assertEqual(outcome["status"], "ok", outcome.get("message"))
        self.assertFalse(marker.exists())

    def run_cli(self, home, argv):
        output = io.StringIO()
        code = None
        with contextlib.redirect_stdout(output):
            try:
                cli.main(["--home", str(home), *argv])
            except SystemExit as exit_request:
                code = exit_request.code
        payload = output.getvalue()
        return code, (json.loads(payload) if payload.strip() else None), payload

    def test_real_module_entry_point(self):
        result = self.prepare(folder=self.repo / "lib")
        binding = self.store.write_binding(result)
        environment = {**os.environ,
                       "GIT_CEILING_DIRECTORIES": str(TMP),
                       "TMPDIR": str(TMP),
                       "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            [sys.executable, "-m", "agent_harness.graph_query", "--binding",
             str(binding), "--question", "what does helper do", "--max-bytes", "6000"],
            capture_output=True, text=True, cwd=str(ROOT), env=environment,
            timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1)
        outcome = json.loads(lines[0])
        self.assertEqual(outcome["status"], "ok")
        self.assertLessEqual(len(lines[0].encode("utf-8")), 6000)
        self.assertEqual(outcome["freshness"]["state"], "matches_working_tree")


# One class per interpreter from GRAPHIFY_TEST_PYTHONS (default: the
# configured interpreter); the class names carry the graphifyy version.
globals().update(graphify_versions.versioned_test_classes(
    "RealQueryTests", RealQueryTestsMixin))


if __name__ == "__main__":
    unittest.main()
