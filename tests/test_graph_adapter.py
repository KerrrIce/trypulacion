"""Focused tests for the offline Graphify adapter (stage 1).

Runs the installed Graphify interpreter(s) against tiny code fixtures under
``.test-tmp``: every real test is generated once per interpreter from
``GRAPHIFY_TEST_PYTHONS`` (default: the configured interpreter at
``~/.local/share/uv/tools/graphifyy/bin/python``), as
``ExtractionTests_0_9_96``-style classes — see ``tests/graphify_versions.py``.
No network, no model calls, no writes outside the fixture area: the adapter
scrubs ``GRAPHIFY_*`` and provider credentials from the child environment and
forces ``GRAPHIFY_BACKEND=none``.
"""

import json
import os
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import graphify_versions

from agent_harness import graph_adapter
from agent_harness.graph_adapter import (
    GraphifyAdapter,
    GraphifyError,
    GraphifyTimeout,
    GraphifyUnavailable,
    GraphifyUnsupported,
)

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-adapter"
GRAPHIFY_PYTHON = os.environ.get(
    "AGENT_HARNESS_GRAPHIFY_PYTHON",
    graph_adapter.DEFAULT_GRAPHIFY_PYTHON,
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


def write_fixture(base: Path, duplicate_symbol: bool = False) -> Path:
    base.mkdir(parents=True)
    (base / "lib").mkdir()
    (base / "tools").mkdir()
    (base / "lib" / "core.py").write_text(CORE_PY, encoding="utf-8")
    (base / "tools" / "cli.py").write_text(CLI_PY, encoding="utf-8")
    if duplicate_symbol:
        (base / "tools" / "dup.py").write_text(DUP_PY, encoding="utf-8")
    return base


def snapshot_tree(base: Path) -> dict:
    files = {}
    for path in sorted(base.rglob("*")):
        if path.is_file():
            files[str(path.relative_to(base))] = path.read_bytes()
    return files


class AdapterFixture(unittest.TestCase):
    """Shared setup: one adapter, a per-test scratch area under .test-tmp.

    ``GRAPHIFY_PYTHON``/``GRAPHIFY_VERSION`` are class attributes so the
    per-version classes generated through ``graphify_versions`` run the same
    tests against a different interpreter each.
    """

    GRAPHIFY_PYTHON = GRAPHIFY_PYTHON
    GRAPHIFY_VERSION = None

    def setUp(self):
        self.scratch = TMP / "-".join(self.id().split(".")[-2:])
        shutil.rmtree(self.scratch, ignore_errors=True)
        self.scratch.mkdir(parents=True)
        self.adapter = GraphifyAdapter(python=self.GRAPHIFY_PYTHON)
        self.source = write_fixture(self.scratch / "export" / "src")

    def tearDown(self):
        shutil.rmtree(self.scratch, ignore_errors=True)

    def build(self, name: str = "out"):
        out = self.scratch / name
        out.mkdir(parents=True, exist_ok=True)
        return out


class ExtractionTestsMixin:
    """Real extraction tests, generated once per interpreter."""

    def test_version_probe_reports_installed_distribution(self):
        version = self.adapter.version()
        self.assertEqual(version, self.GRAPHIFY_VERSION)
        self.assertIn(version, graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS)

    def test_offline_code_extraction_with_zero_model_usage(self):
        out = self.build()
        result = self.adapter.extract(self.source, out)
        self.assertEqual(result["format"], "raw-edges")
        self.assertEqual(result["version"], self.GRAPHIFY_VERSION)
        self.assertIn(result["version"], graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS)
        self.assertGreater(result["node_count"], 0)
        self.assertGreater(result["edge_count"], 0)
        self.assertEqual(result["input_tokens"], 0)
        self.assertEqual(result["output_tokens"], 0)
        self.assertEqual(result["model_usage"], "none")
        self.assertEqual(result["sources"], ["lib/core.py", "tools/cli.py"])
        self.assertTrue(all(not s.startswith("/") for s in result["sources"]))
        graph = json.loads(Path(result["graph_path"]).read_text(encoding="utf-8"))
        self.assertEqual(graph["input_tokens"], 0)
        self.assertEqual(graph["output_tokens"], 0)
        for node in graph["nodes"]:
            self.assertFalse(Path(node["source_file"]).is_absolute(), node)
            self.assertNotIn("..", Path(node["source_file"]).parts, node)

    def test_extraction_survives_poisoned_llm_environment(self):
        # Provider credentials and a cloud backend in the parent environment
        # must not turn the code-only build into a model call.
        old = {k: os.environ.get(k) for k in ("GRAPHIFY_BACKEND", "GEMINI_API_KEY")}
        try:
            os.environ["GRAPHIFY_BACKEND"] = "gemini"
            os.environ["GEMINI_API_KEY"] = "dummy-not-real"
            result = self.adapter.extract(self.source, self.build())
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(result["model_usage"], "none")
        self.assertEqual(result["input_tokens"] + result["output_tokens"], 0)

    def test_no_model_call_with_fake_credentials_and_anthropic_backend(self):
        # Qualification guard (plan part B, item 5), per interpreter: fake
        # provider credentials and a cloud backend selected in the parent
        # environment leave extraction a pure code-only build with zero
        # tokens and the full source list.
        keys = ("GRAPHIFY_BACKEND", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                "GEMINI_API_KEY", "DEEPSEEK_API_KEY")
        old = {key: os.environ.get(key) for key in keys}
        try:
            os.environ["GRAPHIFY_BACKEND"] = "anthropic"
            for key in keys[1:]:
                os.environ[key] = "fake-not-real"
            result = self.adapter.extract(self.source, self.build())
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(result["model_usage"], "none")
        self.assertEqual(result["input_tokens"], 0)
        self.assertEqual(result["output_tokens"], 0)
        self.assertEqual(result["sources"], ["lib/core.py", "tools/cli.py"])
        graph = json.loads(Path(result["graph_path"]).read_text(encoding="utf-8"))
        self.assertEqual(graph["input_tokens"], 0)
        self.assertEqual(graph["output_tokens"], 0)

    def test_relocated_exports_produce_identical_graphs(self):
        first_out = self.build("out-a")
        second_source = write_fixture(self.scratch / "elsewhere" / "deeper" / "copy")
        second_out = self.build("out-b")
        first = self.adapter.extract(self.source, first_out)
        second = self.adapter.extract(second_source, second_out)
        a = json.loads(Path(first["graph_path"]).read_text(encoding="utf-8"))
        b = json.loads(Path(second["graph_path"]).read_text(encoding="utf-8"))
        self.assertEqual(a["nodes"], b["nodes"])
        self.assertEqual(a["edges"], b["edges"])
        self.assertNotEqual(first["graph_path"], second["graph_path"])

    def test_empty_scope_fails_clearly(self):
        empty = self.scratch / "empty"
        empty.mkdir()
        with self.assertRaises(GraphifyError) as ctx:
            self.adapter.extract(empty, self.build())
        self.assertIn("no nodes", str(ctx.exception))

    def test_missing_source_fails_clearly(self):
        with self.assertRaises(GraphifyError) as ctx:
            self.adapter.extract(self.scratch / "does-not-exist", self.build())
        self.assertIn("path not found", str(ctx.exception))


class QueryTestsMixin:
    """Real query-bootstrap tests, generated once per interpreter."""

    def graph_path(self, duplicate_symbol: bool = False) -> Path:
        source = self.source if not duplicate_symbol else write_fixture(
            self.scratch / "dup" / "src", duplicate_symbol=True
        )
        out = self.build("dup-out" if duplicate_symbol else "out")
        return Path(self.adapter.extract(source, out)["graph_path"])

    def test_structured_neighborhood_query_preserves_direction_and_provenance(self):
        path = self.graph_path()
        result = self.adapter.query(path, question="how does main use helper", depth=2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["schema"], "graphify-query/1")
        self.assertGreater(len(result["seeds"]), 0)
        ids = {node["id"] for node in result["nodes"]}
        self.assertIn("tools_cli_main", ids)
        self.assertIn("lib_core_helper", ids)
        for node in result["nodes"]:
            source = Path(node["source_file"])
            self.assertFalse(source.is_absolute(), node)
            self.assertNotIn("..", source.parts, node)
        calls = [
            edge for edge in result["edges"]
            if edge["source"] == "tools_cli_main"
            and edge["target"] == "lib_core_helper"
            and edge["relation"] == "calls"
        ]
        self.assertTrue(calls, result["edges"])
        edge = calls[0]
        self.assertEqual(edge["source_file"], "tools/cli.py")
        self.assertEqual(edge["source_location"], "L6")
        self.assertEqual(edge["confidence"], "EXTRACTED")
        # Directed opposite direction must not be fabricated.
        wrong = [
            edge for edge in result["edges"]
            if edge["source"] == "lib_core_helper" and edge["target"] == "tools_cli_main"
            and edge["relation"] == "calls"
        ]
        self.assertEqual(wrong, [])

    def test_exact_symbol_and_file_seeds(self):
        path = self.graph_path()
        symbol = self.adapter.query(path, seeds=["helper"], depth=1)
        self.assertEqual(symbol["status"], "ok")
        self.assertEqual([seed["id"] for seed in symbol["seeds"]], ["lib_core_helper"])
        ids = {node["id"] for node in symbol["nodes"]}
        self.assertIn("lib_core", ids)  # containing file node

        file = self.adapter.query(path, seeds=["lib/core.py"], depth=1)
        self.assertEqual(file["status"], "ok")
        self.assertEqual([seed["id"] for seed in file["seeds"]], ["lib_core"])
        ids = {node["id"] for node in file["nodes"]}
        self.assertIn("lib_core_helper", ids)
        self.assertIn("lib_core_greeter", ids)

    def test_dfs_mode(self):
        path = self.graph_path()
        result = self.adapter.query(path, seeds=["Greeter"], mode="dfs", depth=2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["query"]["mode"], "dfs")
        ids = {node["id"] for node in result["nodes"]}
        self.assertIn("lib_core_greeter_greet", ids)

    def test_no_match_is_a_status_not_a_failure(self):
        path = self.graph_path()
        result = self.adapter.query(path, question="frobnicate zebra widget", depth=2)
        self.assertEqual(result["status"], "no_match")
        self.assertIn("no matching nodes", result["message"])
        self.assertEqual(result["nodes"], [])
        self.assertEqual(result["edges"], [])

    def test_duplicate_symbol_seed_reports_ambiguity(self):
        path = self.graph_path(duplicate_symbol=True)
        result = self.adapter.query(path, seeds=["helper"], depth=1)
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(len(result["ambiguous_seeds"]), 1)
        candidates = result["ambiguous_seeds"][0]["candidates"]
        files = {candidate["source_file"] for candidate in candidates}
        self.assertEqual(files, {"lib/core.py", "tools/dup.py"})
        self.assertEqual(result["nodes"], [])

    def test_queries_write_nothing_next_to_the_graph(self):
        path = self.graph_path()
        graph_dir = path.parent
        before = snapshot_tree(graph_dir)
        bfs = self.adapter.query(path, question="how does main use helper", depth=2)
        dfs = self.adapter.query(path, seeds=["Greeter"], mode="dfs", depth=2)
        self.assertEqual(bfs["status"], "ok")
        self.assertEqual(dfs["status"], "ok")
        after = snapshot_tree(graph_dir)
        self.assertEqual(before, after)
        self.assertFalse((graph_dir / "cache" / "last_query_stamp").exists())

    def test_bounded_results_truncate_at_record_boundaries(self):
        path = self.graph_path()
        result = self.adapter.query(
            path, question="how does main use helper", depth=2, max_nodes=3, max_edges=4
        )
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["nodes"]), 3)
        self.assertLessEqual(len(result["edges"]), 4)
        included = {node["id"] for node in result["nodes"]}
        for edge in result["edges"]:
            self.assertIn(edge["source"], included)
            self.assertIn(edge["target"], included)
        json.dumps(result)  # bounded result stays valid JSON

    def test_relocated_graphs_answer_identically(self):
        second_source = write_fixture(self.scratch / "moved" / "src")
        second_out = self.build("moved-out")
        path_a = self.graph_path()
        path_b = Path(self.adapter.extract(second_source, second_out)["graph_path"])
        question = "how does main use helper"
        a = self.adapter.query(path_a, question=question, depth=2)
        b = self.adapter.query(path_b, question=question, depth=2)
        for result in (a, b):
            result.pop("graph")
        self.assertEqual(a, b)

    def test_invalid_arguments_are_rejected_before_launch(self):
        path = self.graph_path()
        with self.assertRaises(ValueError):
            self.adapter.query(path, question="x", mode="random-walk")
        with self.assertRaises(ValueError):
            self.adapter.query(path, seeds=["helper"], depth=0)
        with self.assertRaises(ValueError):
            self.adapter.query(path, seeds=[f"seed{i}" for i in range(9)])
        with self.assertRaises(ValueError):
            self.adapter.query(path)

    def test_query_timeout_fails_clearly(self):
        path = self.graph_path()
        slow = GraphifyAdapter(python=self.GRAPHIFY_PYTHON, query_timeout=0.01)
        with self.assertRaises(GraphifyTimeout):
            slow.query(path, question="how does main use helper", depth=2)


class RejectionTestsMixin:
    """Real malformed-graph refusals, generated once per interpreter."""

    def make_graph(self, payload) -> Path:
        target = self.scratch / "graph.json"
        if isinstance(payload, str):
            target.write_text(payload, encoding="utf-8")
        else:
            target.write_text(json.dumps(payload), encoding="utf-8")
        return target

    def base_graph(self) -> dict:
        return {
            "nodes": [
                {"id": "a", "label": "a()", "source_file": "a.py", "source_location": "L1"},
                {"id": "b", "label": "b()", "source_file": "a.py", "source_location": "L2"},
            ],
            "edges": [
                {"source": "a", "target": "b", "relation": "calls",
                 "confidence": "EXTRACTED", "source_file": "a.py", "source_location": "L3"}
            ],
            "input_tokens": 0,
            "output_tokens": 0,
        }

    def test_malformed_json_rejected(self):
        path = self.make_graph("{not json")
        result = self.adapter.query(path, seeds=["a"])
        self.assertEqual(result["status"], "malformed_graph")
        self.assertIn("not valid JSON", result["message"])

    def test_dangling_edge_endpoints_rejected(self):
        graph = self.base_graph()
        graph["edges"][0]["target"] = "missing"
        result = self.adapter.query(self.make_graph(graph), seeds=["a"])
        self.assertEqual(result["status"], "malformed_graph")
        self.assertIn("missing", result["message"])

    def test_duplicate_node_ids_rejected(self):
        graph = self.base_graph()
        graph["nodes"].append(dict(graph["nodes"][0]))
        result = self.adapter.query(self.make_graph(graph), seeds=["a"])
        self.assertEqual(result["status"], "malformed_graph")

    def test_unknown_graph_format_rejected(self):
        graph = self.base_graph()
        del graph["edges"]
        result = self.adapter.query(self.make_graph(graph), seeds=["a"])
        self.assertEqual(result["status"], "unsupported_graph_format")

    def test_escaping_source_paths_rejected(self):
        graph = self.base_graph()
        graph["nodes"][0]["source_file"] = "../outside.py"
        self.assertEqual(
            self.adapter.query(self.make_graph(graph), seeds=["a"])["status"],
            "escaping_source_path",
        )
        graph = self.base_graph()
        graph["nodes"][1]["source_file"] = "/etc/passwd"
        self.assertEqual(
            self.adapter.query(self.make_graph(graph), seeds=["a"])["status"],
            "escaping_source_path",
        )

    def test_unsupported_version_rejected_on_both_paths(self):
        strict = GraphifyAdapter(python=self.GRAPHIFY_PYTHON, supported_versions=("0.0.1",))
        with self.assertRaises(GraphifyUnsupported):
            strict.extract(self.source, self.build())
        path = Path(self.adapter.extract(self.source, self.build())["graph_path"])
        result = strict.query(path, seeds=["helper"])
        self.assertEqual(result["status"], "unsupported_version")
        self.assertIn("0.0.1", result["message"])


class InterpreterTests(unittest.TestCase):
    def test_missing_interpreter_fails_clearly(self):
        missing = str(Path(__file__).resolve().parent / "no-such-python")
        adapter = GraphifyAdapter(python=missing)
        with self.assertRaises(GraphifyUnavailable):
            adapter.version()
        with self.assertRaises(GraphifyUnavailable):
            adapter.extract(Path("."), Path("."))

    def test_child_environment_is_scrubbed(self):
        adapter = GraphifyAdapter(python=GRAPHIFY_PYTHON if HAVE_GRAPHIFY else "python3")
        saved = {
            k: os.environ.get(k)
            for k in ("GRAPHIFY_BACKEND", "GRAPHIFY_QUERY_LOG", "GEMINI_API_KEY", "PYTHONPATH")
        }
        try:
            os.environ["GRAPHIFY_BACKEND"] = "gemini"
            os.environ["GRAPHIFY_QUERY_LOG"] = "query-log.jsonl"
            os.environ["GEMINI_API_KEY"] = "dummy"
            os.environ["PYTHONPATH"] = "/definitely/not/here"
            env = adapter._child_env(git_ceiling=Path("/tmp/ceiling"))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(env["GRAPHIFY_BACKEND"], "none")
        self.assertNotIn("GRAPHIFY_QUERY_LOG", env)
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertNotIn("PYTHONPATH", env)
        self.assertEqual(env["GIT_CEILING_DIRECTORIES"], "/tmp/ceiling")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")


class UntestedVersionRefusalTests(unittest.TestCase):
    """An interpreter reporting an untested version fails closed.

    Uses a fake toolchain interpreter (a stub that answers the adapter's
    version probe with 0.9.95 — a version between the two supported ones —
    and nothing else), so the refusal is exercised without installing
    anything and regardless of which real interpreters are configured.
    """

    def test_fake_toolchain_reporting_untested_version_is_refused(self):
        scratch = TMP / "untested-version"
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        fake = scratch / "python"
        fake.write_text(
            "#!/bin/sh\n"
            "# Fake interpreter: reports graphifyy 0.9.95 to any version probe.\n"
            "case \"$2\" in *graphifyy*) echo 0.9.95; exit 0;; esac\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake.chmod(0o700)
        source = write_fixture(scratch / "src")

        adapter = GraphifyAdapter(python=str(fake))
        self.assertEqual(adapter.version(), "0.9.95")
        self.assertNotIn("0.9.95", graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS)
        with self.assertRaises(GraphifyUnsupported) as ctx:
            adapter.extract(source, scratch / "out")
        self.assertEqual(ctx.exception.status, "unsupported_version")
        self.assertIn("0.9.95", str(ctx.exception))
        for supported in graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS:
            self.assertIn(supported, str(ctx.exception))
        # Nothing was built: the refusal happens before the CLI is launched.
        self.assertEqual(list((scratch / "out").iterdir()), [])


# One class per interpreter from GRAPHIFY_TEST_PYTHONS (default: the
# configured interpreter); the class names carry the graphifyy version.
globals().update({
    **graphify_versions.versioned_test_classes(
        "ExtractionTests", ExtractionTestsMixin, AdapterFixture),
    **graphify_versions.versioned_test_classes(
        "QueryTests", QueryTestsMixin, AdapterFixture),
    **graphify_versions.versioned_test_classes(
        "RejectionTests", RejectionTestsMixin, AdapterFixture),
})


if __name__ == "__main__":
    unittest.main()
