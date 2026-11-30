"""Controller-owned graph storage tests (stage 2).

Covers the storage half of docs/plans/GRAPHIFY_INTEGRATION_PLAN.md: strict
optional configuration, snapshot/export preparation with dirty/staged/untracked
work, scope/worktree/repository identity separation, corpus-based artifact
reuse (docs-only edits), atomic immutable publication, corruption rejection,
interrupted-build recovery, concurrent same-key deduplication and mutable
checkout scanning. Expensive and failing builds are faked; the real Graphify
extraction tests (``RealBuildTests_*``) are generated once per interpreter
from ``GRAPHIFY_TEST_PYTHONS`` (default: the configured interpreter) — see
``tests/graphify_versions.py``. Every fixture repository and store lives
under ``.test-tmp``; nothing writes outside it.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import graphify_versions

from agent_harness import graph, graph_adapter
from agent_harness.config import Config
from agent_harness.folder import Folder
from agent_harness.graph import (
    DEFAULT_EXCLUDED_DIRS,
    GraphConfigError,
    GraphStore,
    GraphifySettings,
    InvalidArtifact,
    admitted_inputs,
    check_artifact,
    compute_identity,
    parse_graphify,
    policy_document,
    read_artifact,
    repository_identity,
    validate_artifact,
    working_inputs,
    working_state,
)
from agent_harness.graph_adapter import (
    ExtractionError,
    GraphifyAdapter,
    GraphifyTimeout,
    GraphifyUnavailable,
    GraphifyUnsupported,
)

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".test-tmp" / "graph-storage"
GRAPHIFY_PYTHON = os.environ.get(
    "AGENT_HARNESS_GRAPHIFY_PYTHON", graph_adapter.DEFAULT_GRAPHIFY_PYTHON
)
GRAPHIFY_PYTHON = os.path.expanduser(GRAPHIFY_PYTHON)
HAVE_GRAPHIFY = Path(GRAPHIFY_PYTHON).exists()

CORE_PY = '''"""Core helpers."""

def helper(value):
    return value * 2


class Greeter:
    def greet(self, name):
        return f"hello {name}"


def uses_helper(x):
    return helper(x) + 1
'''

CLI_PY = '''from lib.core import Greeter


def main():
    print(Greeter().greet("world"))
'''

OTHER_PY = '''def unrelated():
    return 42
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
    """A tiny well-formed raw-edges graph derived from the admitted sources."""
    sources = sorted(path.relative_to(source).as_posix()
                     for path in source.rglob("*.py"))
    nodes, edges = [], []
    previous = None
    for rel in sources:
        node_id = rel[:-len(".py")].replace("/", "_")
        nodes.append({"id": node_id, "label": Path(rel).stem, "source_file": rel,
                      "source_location": "L1"})
        if previous is not None:
            edges.append({"source": previous, "target": node_id,
                          "relation": "calls", "confidence": "EXTRACTED",
                          "source_file": sources[0], "source_location": "L2"})
        previous = node_id
    return {"nodes": nodes, "edges": edges, "input_tokens": 0, "output_tokens": 0}


class StorageCase(unittest.TestCase):
    """A fixture repository plus a graph store with a fake builder."""

    def setUp(self):
        self.dir = TMP / self.id().split(".", 2)[-1].replace(".", "-")
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.repo = make_repo(self.dir / "repo")
        self.runtime = self.dir / "runtime"
        self.builds = []
        self.builder_seen = []
        self.build_started = threading.Event()
        self.build_delay = 0.0
        self.build_error = None
        self.store = self.new_store()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def new_store(self, **kwargs):
        kwargs.setdefault("toolchain", dict(FAKE_TOOLCHAIN))
        kwargs.setdefault("builder", self.builder)
        return GraphStore(
            self.runtime,
            GraphifySettings(enabled=True, python=GRAPHIFY_PYTHON),
            **kwargs,
        )

    def builder(self, source: Path, out_dir: Path) -> dict:
        self.builds.append((Path(source), Path(out_dir)))
        # The corpus is deleted with the preparation after publishing, so
        # record what the builder actually saw while it ran.
        self.builder_seen.extend(
            sorted(path.relative_to(source).as_posix()
                   for path in Path(source).rglob("*") if path.is_file()))
        self.build_started.set()
        if self.build_delay:
            time.sleep(self.build_delay)
        if self.build_error is not None:
            # A failing real build still leaves staging output behind.
            out = Path(out_dir) / "graphify-out"
            out.mkdir(parents=True, exist_ok=True)
            (out / "graph.json").write_text('{"nodes": []}', encoding="utf-8")
            raise self.build_error
        built = fake_graph(source)
        out = Path(out_dir) / "graphify-out"
        out.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(built, indent=2)
        (out / "graph.json").write_text(payload, encoding="utf-8")
        return {
            "graph_path": str(out / "graph.json"),
            "format": "raw-edges",
            "version": FAKE_TOOLCHAIN["version"],
            "node_count": len(built["nodes"]),
            "edge_count": len(built["edges"]),
            "sources": sorted({node["source_file"] for node in built["nodes"]}),
            "input_tokens": 0,
            "output_tokens": 0,
            "model_usage": "none",
            "build_mode": "code-only",
            "duration_seconds": 0.01,
            "graph_sha256": hashlib.sha256(payload.encode()).hexdigest(),
        }

    def prepare(self, folder=None, **kwargs):
        return self.store.prepare(Folder(folder or self.repo), **kwargs)

    def artifact_names(self, result):
        return sorted(path.name for path in Path(result["artifact"]).iterdir())


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = TMP / self.id().split(".", 2)[-1].replace(".", "-")
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_omitted_section_means_disabled(self):
        self.assertFalse(parse_graphify(None).enabled)
        cfg = Config()
        cfg.save(self.dir / "config.json")
        loaded = Config.load(self.dir / "config.json")
        self.assertIsNone(loaded.graphify)
        self.assertFalse(parse_graphify(loaded.graphify).enabled)

    def test_disabled_section_stays_disabled(self):
        settings = parse_graphify({"enabled": False, "python": "/opt/gf/bin/python"})
        self.assertFalse(settings.enabled)

    def test_enabled_section_parses_with_caps(self):
        settings = parse_graphify({
            "enabled": True, "python": "/opt/gf/bin/python",
            "query_budget_tokens": 900, "query_max_bytes": 8192,
            "build_timeout_seconds": 60, "query_timeout_seconds": 5,
        })
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.query_budget_tokens, 900)
        self.assertEqual(settings.build_timeout_seconds, 60)

    def test_malformed_sections_are_configuration_errors(self):
        cases = [
            {"enabled": "yes"},
            {"enabled": True, "python": "relative/python"},
            {"enabled": True, "python": 3},
            {"enabled": True, "build_timeout_seconds": 0},
            {"enabled": True, "build_timeout_seconds": True},
            {"enabled": True, "query_timeout_seconds": "10"},
            {"enabled": True, "query_budget_tokens": 0},
            {"enabled": True, "query_max_bytes": 10},         # below the floor
            {"enabled": True, "query_budget_tokens": 10**9},  # above the cap
            {"enabled": True, "unknown": 1},
            {"enabled": True, "supported_versions": []},
            ["enabled"],
        ]
        for section in cases:
            with self.assertRaises(GraphConfigError, msg=repr(section)):
                parse_graphify(section)
        self.assertTrue(issubclass(GraphConfigError, ValueError))

    def test_config_load_validates_graphify_section(self):
        cfg = Config()
        cfg.graphify = {"enabled": True, "python": "/opt/gf/bin/python",
                        "build_timeout_seconds": 90}
        cfg.save(self.dir / "config.json")
        loaded = Config.load(self.dir / "config.json")
        self.assertEqual(loaded.graphify["build_timeout_seconds"], 90)
        cfg.graphify = {"enabled": True, "build_timeout_seconds": 0}
        cfg.save(self.dir / "config.json")
        with self.assertRaises(ValueError):
            Config.load(self.dir / "config.json")

    def test_tested_version_allowlist_is_not_profile_configurable(self):
        # AM-004: profile configuration must not widen the adapter's tested
        # graphifyy compatibility allowlist.
        with self.assertRaises(GraphConfigError):
            parse_graphify({"enabled": True, "supported_versions": ["99.0.0"]})
        settings = parse_graphify({"enabled": True, "python": "/opt/gf/bin/python"})
        self.assertFalse(hasattr(settings, "supported_versions"))
        # The tested-version allowlist is pinned here on purpose: widening it
        # is a code change that requires the qualification checklist in
        # docs/INTEGRATIONS.md (audit plus per-version real tests).
        self.assertEqual(graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS,
                         ("0.9.92", "0.9.96", "0.9.97"))


class IdentityTests(StorageCase):
    def make_copy(self, name):
        copy = self.dir / name
        shutil.copytree(self.repo, copy, symlinks=True)
        return copy

    def test_identity_stable_across_export_relocation(self):
        first, second = self.make_copy("export-a"), self.make_copy("export-b")
        inputs_a = admitted_inputs(first, code_extensions=[".py"])
        inputs_b = admitted_inputs(second, code_extensions=[".py"])
        self.assertEqual(inputs_a["digest"], inputs_b["digest"])
        identity_a = compute_identity(repository="r-x", scope=".", inputs=inputs_a,
                                      policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                                      adapter={"sha256": "a" * 64})
        identity_b = compute_identity(repository="r-x", scope=".", inputs=inputs_b,
                                      policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                                      adapter={"sha256": "a" * 64})
        self.assertEqual(identity_a["graph_id"], identity_b["graph_id"])

    def test_identity_separates_content_scope_policy_toolchain_adapter(self):
        inputs = admitted_inputs(self.repo, code_extensions=[".py"])
        base = compute_identity(repository="r-x", scope=".", inputs=inputs,
                                policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                                adapter={"sha256": "a" * 64})["graph_id"]
        drifted = self.make_copy("content")
        (drifted / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        different = [
            compute_identity(repository="r-x", scope=".",
                             inputs=admitted_inputs(drifted, code_extensions=[".py"]),
                             policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                             adapter={"sha256": "a" * 64})["graph_id"],
            compute_identity(repository="r-x", scope="lib", inputs=inputs,
                             policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                             adapter={"sha256": "a" * 64})["graph_id"],
            compute_identity(repository="r-x", scope=".", inputs=inputs,
                             policy=policy_document(excluded_dirs=frozenset({"only-git"})),
                             toolchain=FAKE_TOOLCHAIN,
                             adapter={"sha256": "a" * 64})["graph_id"],
            compute_identity(repository="r-x", scope=".", inputs=inputs,
                             policy=policy_document(),
                             toolchain={**FAKE_TOOLCHAIN, "package_digest": "0" * 64},
                             adapter={"sha256": "a" * 64})["graph_id"],
            compute_identity(repository="r-x", scope=".", inputs=inputs,
                             policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                             adapter={"sha256": "b" * 64})["graph_id"],
            compute_identity(repository="r-y", scope=".", inputs=inputs,
                             policy=policy_document(), toolchain=FAKE_TOOLCHAIN,
                             adapter={"sha256": "a" * 64})["graph_id"],
        ]
        self.assertEqual(len(set(different)), len(different))
        for value in different:
            self.assertNotEqual(value, base)

    def test_admitted_inputs_exclude_and_report_coverage(self):
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "dep.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "graphify-out").mkdir()
        (self.repo / "graphify-out" / "stale.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "big.py").write_text("x = 1\n" * 200_000, encoding="utf-8")
        (self.repo / "notes").mkdir()
        (self.repo / "notes" / "design.md").write_text("docs\n", encoding="utf-8")
        (self.repo / "link.py").symlink_to(self.repo / "lib" / "core.py")
        inputs = admitted_inputs(self.repo, code_extensions=[".py"],
                                 max_file_bytes=100_000)
        self.assertEqual([path for path, _ in inputs["files"]],
                         ["lib/core.py", "tools/cli.py"])
        self.assertEqual(inputs["counts"]["skipped_unsupported"], 2)  # README.md, design.md
        self.assertEqual(inputs["skipped"]["unsupported_by_extension"], {".md": 2})
        self.assertEqual(inputs["counts"]["skipped_oversized"], 1)
        self.assertEqual(inputs["skipped"]["oversized"]["paths"], ["big.py"])
        self.assertEqual(inputs["counts"]["skipped_symlinks"], 1)
        self.assertEqual(sorted(inputs["skipped"]["excluded_directories"]["paths"]),
                         [".git", "graphify-out", "node_modules"])

    def test_setup_bookkeeping_files_are_excluded_from_every_corpus_view(self):
        # AM-003: setup/plugin bookkeeping must never enter the admitted
        # corpus, the working scan, the extraction policy or a real build,
        # even when the parser's extension list admits it.
        (self.repo / ".dev-repo.json").write_text("{}", encoding="utf-8")
        inputs = admitted_inputs(self.repo, code_extensions=[".py", ".json"])
        self.assertNotIn(".dev-repo.json", dict(inputs["files"]))
        self.assertIn(".dev-repo.json",
                      inputs["skipped"].get("excluded_files", {}).get("paths", []))
        working = working_inputs(Folder(self.repo), code_extensions=[".py", ".json"])
        self.assertNotIn(".dev-repo.json", dict(working["files"]))
        self.assertIn(".dev-repo.json", policy_document()["excluded_files"])

    def test_setup_bookkeeping_never_enters_identity_or_freshness(self):
        (self.repo / ".dev-repo.json").write_text("{}", encoding="utf-8")
        (self.repo / "data.json").write_text('{"a": 1}\n', encoding="utf-8")
        store = self.new_store(
            toolchain={**FAKE_TOOLCHAIN, "code_extensions": [".py", ".json"]})
        result = store.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready")
        admitted = [path for path, _ in result["manifest"]["inputs"]["files"]]
        self.assertIn("data.json", admitted)
        self.assertNotIn(".dev-repo.json", admitted)
        self.assertEqual(result["manifest"]["policy"]["excluded_files"],
                         [".dev-repo.json"])
        # Setup rewriting its bookkeeping never makes a graph stale.
        folder = Folder(self.repo)
        self.assertEqual(working_state(folder, result["manifest"])["status"], "match")
        (self.repo / ".dev-repo.json").write_text('{"rewritten": true}\n', encoding="utf-8")
        self.assertEqual(working_state(folder, result["manifest"])["status"], "match")


class PreparationTests(StorageCase):
    def test_prepare_publishes_valid_artifact_from_dirty_state(self):
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# dirty\n", encoding="utf-8")
        (self.repo / "staged.py").write_text("staged = 1\n", encoding="utf-8")
        git(self.repo, "add", "staged.py")
        (self.repo / "untracked.py").write_text("fresh = 2\n", encoding="utf-8")
        head = git(self.repo, "rev-parse", "HEAD")
        status_before = git(self.repo, "status", "--porcelain")

        result = self.prepare()

        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["reused"])
        self.assertEqual(self.artifact_names(result),
                         ["graph.json", "manifest.json", "vocabulary.json"])
        manifest = result["manifest"]
        admitted = dict(manifest["inputs"]["files"])
        self.assertEqual(sorted(admitted),
                         ["lib/core.py", "staged.py", "tools/cli.py", "untracked.py"])
        self.assertEqual(manifest["binding"]["tree"],
                         Folder(self.repo).tree(result["binding"]["snapshot"]))
        self.assertEqual(manifest["scope"]["relative"], ".")
        self.assertEqual(manifest["build"]["model_usage"], "none")
        self.assertEqual(manifest["graph"]["sources"], sorted(admitted))
        # The user's checkout is untouched, and staging never landed in it.
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status_before)
        self.assertFalse((self.repo / "graphify-out").exists())
        self.assertEqual(git(self.repo, "for-each-ref", "refs/agent-manager"), "")
        # Publication layout: runtime/graphs/<repo>/<scope>/<graph>.
        relative = Path(result["artifact"]).relative_to(self.runtime / "graphs")
        self.assertEqual(relative.parts[0], repository_identity(Folder(self.repo)))
        self.assertEqual(relative.parts[1], "_root")
        validate_artifact(result["artifact"])

    def test_identity_changes_for_dirty_staged_and_untracked_edits(self):
        first = self.prepare()
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# dirty\n", encoding="utf-8")
        second = self.prepare()
        git(self.repo, "add", "lib/core.py")
        third = self.prepare()  # staged edit: identical content, same corpus
        (self.repo / "untracked.py").write_text("fresh = 1\n", encoding="utf-8")
        fourth = self.prepare()
        ids = {first["graph_id"], second["graph_id"], third["graph_id"], fourth["graph_id"]}
        self.assertEqual(len(ids), 3)
        self.assertNotEqual(second["graph_id"], fourth["graph_id"])
        for result in (first, second, fourth):
            self.assertEqual(result["status"], "ready")
        self.assertEqual(len(self.store.published_artifacts()), 3)
        for artifact in self.store.published_artifacts():
            validate_artifact(artifact)

    def test_ignored_and_generated_files_are_not_indexed(self):
        first = self.prepare()
        (self.repo / ".gitignore").write_text("gen/\n", encoding="utf-8")
        (self.repo / "gen").mkdir()
        (self.repo / "gen" / "skip.py").write_text("skip = 1\n", encoding="utf-8")
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "dep.py").write_text("dep = 1\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore", "-f", "node_modules/dep.py")
        git(self.repo, "commit", "-qm", "ignore generated output")
        second = self.prepare()
        self.assertEqual(second["graph_id"], first["graph_id"])
        self.assertTrue(second["reused"])
        admitted = [path for path, _ in second["manifest"]["inputs"]["files"]]
        self.assertNotIn("gen/skip.py", admitted)
        self.assertNotIn("node_modules/dep.py", admitted)
        self.assertEqual(len(self.builds), 1)

    def test_docs_only_change_reuses_artifact_with_new_binding(self):
        first = self.prepare()
        graph_before = (Path(first["artifact"]) / "graph.json").read_bytes()
        (self.repo / "README.md").write_text("New documentation\n", encoding="utf-8")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "plan.md").write_text("plans\n", encoding="utf-8")
        second = self.prepare()
        self.assertEqual(second["status"], "ready")
        self.assertEqual(second["graph_id"], first["graph_id"])
        self.assertTrue(second["reused"])
        self.assertNotEqual(second["binding"]["snapshot"], first["binding"]["snapshot"])
        self.assertNotEqual(second["binding"]["tree"], first["binding"]["tree"])
        self.assertEqual((Path(second["artifact"]) / "graph.json").read_bytes(), graph_before)
        self.assertEqual(len(self.builds), 1)
        # The published manifest still records the first build's binding.
        self.assertEqual(second["manifest"]["binding"]["tree"], first["binding"]["tree"])

    def test_subfolder_scope_indexes_only_that_folder(self):
        (self.repo / "other").mkdir()
        (self.repo / "other" / "misc.py").write_text(OTHER_PY, encoding="utf-8")
        git(self.repo, "add", "other")
        git(self.repo, "commit", "-qm", "add unrelated module")
        result = self.store.prepare(Folder(self.repo / "lib"))
        self.assertEqual(result["status"], "ready")
        manifest = result["manifest"]
        self.assertEqual(manifest["scope"]["relative"], "lib")
        self.assertEqual([path for path, _ in manifest["inputs"]["files"]], ["core.py"])
        self.assertEqual(manifest["scope"]["source_map"]["repository_prefix"], "lib/")
        self.assertEqual(manifest["graph"]["sources"], ["core.py"])
        root_result = self.prepare()
        self.assertNotEqual(root_result["graph_id"], result["graph_id"])
        self.assertIn("other/misc.py",
                      [path for path, _ in root_result["manifest"]["inputs"]["files"]])
        self.assertEqual(result["binding"]["scope"]["path"], str(self.repo / "lib"))

    def test_worktrees_share_artifacts_but_keep_bindings_separate(self):
        first = self.prepare()
        worktree = self.dir / "worktree"
        git(self.repo, "worktree", "add", "-q", str(worktree))
        try:
            folder = Folder(worktree)
            self.assertEqual(repository_identity(folder),
                             repository_identity(Folder(self.repo)))
            second = self.store.prepare(folder)
            self.assertEqual(second["status"], "ready")
            self.assertEqual(second["graph_id"], first["graph_id"])
            self.assertTrue(second["reused"])
            self.assertEqual(second["binding"]["worktree"]["root"], str(worktree.resolve()))
            self.assertEqual(second["binding"]["repository"]["id"],
                             first["binding"]["repository"]["id"])
            # The shared published manifest still describes the first build.
            self.assertEqual(second["manifest"]["worktree"]["root"], str(self.repo))
            self.assertEqual(len(self.builds), 1)
        finally:
            git(self.repo, "worktree", "remove", "--force", str(worktree))

    def test_separate_repositories_never_share_artifacts(self):
        other = make_repo(self.dir / "other-repo")
        first = self.prepare()
        second = self.store.prepare(Folder(other))
        self.assertNotEqual(first["graph_id"], second["graph_id"])
        self.assertEqual(len(self.store.published_artifacts()), 2)
        repos = {path.relative_to(self.runtime / "graphs").parts[0]
                 for path in self.store.published_artifacts()}
        self.assertEqual(len(repos), 2)

    def test_empty_scope_reports_unavailable_corpus(self):
        docs_only = self.dir / "docs-repo"
        docs_only.mkdir()
        git(docs_only, "init", "-q", "-b", "main")
        git(docs_only, "config", "user.name", "Test")
        git(docs_only, "config", "user.email", "test@example.invalid")
        (docs_only / "README.md").write_text("only docs\n", encoding="utf-8")
        git(docs_only, "add", ".")
        git(docs_only, "commit", "-qm", "docs")
        result = self.store.prepare(Folder(docs_only))
        self.assertEqual(result["status"], "empty_scope")
        self.assertIn("no supported code files", result["reason"])
        self.assertTrue(result["binding"]["snapshot"])
        self.assertEqual(self.store.published_artifacts(), [])
        visible = [entry.name for entry in (self.runtime / "graphs").iterdir()
                   if not entry.name.startswith(".")]
        self.assertEqual(visible, [])

    def test_repository_lock_contention_reports_folder_busy(self):
        folder = Folder(self.repo)
        fd = folder.lock(self.runtime / "locks", "worker-call-1")
        try:
            result = self.prepare()
        finally:
            os.close(fd)
        self.assertEqual(result["status"], "folder_busy")
        self.assertEqual(result["holder"]["holder"], "worker-call-1")
        self.assertEqual(self.builds, [])
        # Once free, preparation proceeds.
        self.assertEqual(self.prepare()["status"], "ready")

    def test_additions_deletions_and_renames_change_identity(self):
        first = self.prepare()
        (self.repo / "lib" / "extra.py").write_text("extra = 1\n", encoding="utf-8")
        added = self.prepare()
        (self.repo / "lib" / "extra.py").unlink()
        removed = self.prepare()  # back to the original corpus: reuse, not rebuild
        (self.repo / "tools" / "cli.py").rename(self.repo / "tools" / "main.py")
        renamed = self.prepare()
        ids = {first["graph_id"], added["graph_id"], renamed["graph_id"]}
        self.assertEqual(len(ids), 3)
        self.assertEqual(removed["graph_id"], first["graph_id"])
        self.assertTrue(removed["reused"])
        self.assertEqual([path for path, _ in renamed["manifest"]["inputs"]["files"]],
                         ["lib/core.py", "tools/main.py"])

    def test_policy_and_toolchain_identity_changes_rebuild(self):
        first = self.prepare()
        narrower = self.new_store(
            excluded_dirs=DEFAULT_EXCLUDED_DIRS - {"vendor"})
        second = narrower.prepare(Folder(self.repo))
        self.assertEqual(second["status"], "ready")
        self.assertNotEqual(second["graph_id"], first["graph_id"])
        upgraded = self.new_store(toolchain={**FAKE_TOOLCHAIN, "package_digest": "0" * 64})
        third = upgraded.prepare(Folder(self.repo))
        self.assertEqual(third["status"], "ready")
        self.assertNotEqual(third["graph_id"], first["graph_id"])
        published = [path for path in (self.runtime / "graphs").glob("*/*/*")
                     if path.is_dir()]
        self.assertEqual(len(published), 3)

    def test_unsupported_toolchain_fails_closed_without_building(self):
        store = self.new_store(toolchain={**FAKE_TOOLCHAIN, "version": "0.9.93"})
        result = store.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "unsupported_version")
        self.assertIn("0.9.93", result["reason"])
        self.assertEqual(self.builds, [])

    def test_disabled_store_reports_disabled(self):
        store = GraphStore(self.runtime, GraphifySettings(enabled=False))
        self.assertFalse(store.enabled)
        result = store.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(self.builds, [])

    def test_scope_escape_is_rejected(self):
        result = self.prepare(scope="../outside")
        self.assertEqual(result["status"], "invalid_scope")

    def test_builder_sees_exactly_the_admitted_corpus(self):
        # AM-002: extraction must receive a corpus holding only the admitted
        # inputs — excluded, unsupported, oversized and symlinked files never
        # reach the parser, whatever the builder walks.
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor" / "skip.py").write_text("skip = 1\n", encoding="utf-8")
        (self.repo / "notes.md").write_text("docs\n", encoding="utf-8")
        os.symlink("lib/core.py", self.repo / "link.py")
        (self.repo / ".graphifyignore").write_text("tools/\n", encoding="utf-8")
        result = self.prepare()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.builder_seen, ["lib/core.py", "tools/cli.py"])
        self.assertNotIn("vendor/skip.py", result["sources"])
        self.assertEqual(result["manifest"]["graph"]["sources"],
                         ["lib/core.py", "tools/cli.py"])


class PublicationTests(StorageCase):
    def test_concurrent_same_key_preparations_build_once(self):
        self.build_delay = 0.5
        results = []

        def run():
            results.append(self.prepare())

        first = threading.Thread(target=run)
        first.start()
        self.assertTrue(self.build_started.wait(timeout=10))
        # The second preparation captures its own snapshot (the repository lock
        # is free again) and then waits on the per-key artifact lock.
        second = threading.Thread(target=run)
        second.start()
        first.join(timeout=30)
        second.join(timeout=30)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(len(self.builds), 1)
        self.assertEqual([result["status"] for result in results], ["ready", "ready"])
        self.assertEqual(sorted(result["reused"] for result in results), [False, True])
        self.assertEqual(results[0]["graph_id"], results[1]["graph_id"])
        self.assertEqual(len(self.store.published_artifacts()), 1)

    def test_failed_build_publishes_nothing(self):
        self.build_error = ExtractionError("graphify extract failed (exit 1): boom")
        result = self.prepare()
        self.assertEqual(result["status"], "build_failed")
        self.assertIn("boom", result["reason"])
        self.assertEqual(self.store.published_artifacts(), [])
        visible = [entry for entry in (self.runtime / "graphs").iterdir()
                   if not entry.name.startswith(".")]
        self.assertEqual(visible, [])
        # Staging leftovers live under graphs/.staging, distinguishable from
        # published data, and are cleaned up with the preparation.
        staging = self.runtime / "graphs" / ".staging"
        self.assertTrue(not staging.exists() or list(staging.iterdir()) == [])
        self.assertFalse((self.repo / "graphify-out").exists())

    def test_timeout_and_unavailable_builders_map_to_statuses(self):
        self.build_error = GraphifyTimeout("graphify extract timed out after 120s")
        self.assertEqual(self.prepare()["status"], "timeout")
        self.build_error = GraphifyUnavailable("Graphify interpreter not found")
        self.assertEqual(self.prepare()["status"], "unavailable")
        self.build_error = GraphifyUnsupported("graphifyy 0.8.0 is not a tested adapter version")
        self.assertEqual(self.prepare()["status"], "unsupported_version")
        self.assertEqual(self.store.published_artifacts(), [])

    def test_failed_rebuild_cannot_replace_valid_artifact(self):
        first = self.prepare()
        artifact = Path(first["artifact"])
        graph_before = (artifact / "graph.json").read_bytes()
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        self.build_error = ExtractionError("extract failed")
        result = self.prepare()
        self.assertEqual(result["status"], "build_failed")
        self.assertEqual((artifact / "graph.json").read_bytes(), graph_before)
        validate_artifact(artifact)
        self.assertEqual(len(self.store.published_artifacts()), 1)

    def test_corrupt_graph_is_rejected_not_silently_used(self):
        result = self.prepare()
        artifact = Path(result["artifact"])
        (artifact / "graph.json").write_text("{not json", encoding="utf-8")
        problems = check_artifact(artifact)
        self.assertTrue(any("not valid JSON" in problem for problem in problems))
        with self.assertRaises(InvalidArtifact):
            read_artifact(artifact)
        again = self.prepare()
        self.assertEqual(again["status"], "invalid_artifact")
        self.assertEqual((artifact / "graph.json").read_text(encoding="utf-8"), "{not json")
        # ...and a rebuild for a different key is unaffected.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        self.assertEqual(self.prepare()["status"], "ready")

    def test_corrupt_vocabulary_and_manifest_are_rejected(self):
        result = self.prepare()
        artifact = Path(result["artifact"])
        backup = (artifact / "vocabulary.json").read_bytes()
        (artifact / "vocabulary.json").write_text("[]", encoding="utf-8")
        problems = check_artifact(artifact)
        self.assertTrue(any("vocabulary" in problem for problem in problems))
        with self.assertRaises(InvalidArtifact):
            validate_artifact(artifact)
        (artifact / "vocabulary.json").write_bytes(backup)
        validate_artifact(artifact)

        manifest = json.loads((artifact / "manifest.json").read_text(encoding="utf-8"))
        manifest["status"] = "incomplete"
        (artifact / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(any("not complete" in problem for problem in check_artifact(artifact)))
        manifest["status"] = "complete"
        manifest["graph"]["node_count"] += 5
        (artifact / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(any("node count" in problem for problem in check_artifact(artifact)))
        manifest["graph"]["node_count"] -= 5
        manifest["schema"] = "agent-manager-graph/999"
        (artifact / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertTrue(any("unsupported manifest schema" in problem
                            for problem in check_artifact(artifact)))
        (artifact / "manifest.json").write_text("{trunc", encoding="utf-8")
        self.assertTrue(any("manifest" in problem for problem in check_artifact(artifact)))

    def test_tampered_graph_content_fails_hash_check(self):
        result = self.prepare()
        artifact = Path(result["artifact"])
        tampered = json.loads((artifact / "graph.json").read_text(encoding="utf-8"))
        tampered["nodes"][0]["label"] = "tampered"
        (artifact / "graph.json").write_text(json.dumps(tampered), encoding="utf-8")
        problems = check_artifact(artifact)
        self.assertTrue(any("does not match the manifest graph hash" in problem
                            for problem in problems))

    def test_identity_mismatch_is_incompatible(self):
        result = self.prepare()
        other = compute_identity(repository="r-x", scope=".",
                                 inputs=admitted_inputs(self.repo, code_extensions=[".py"]),
                                 policy=policy_document(),
                                 toolchain={**FAKE_TOOLCHAIN, "version": "0.9.91"},
                                 adapter={"sha256": "a" * 64})
        with self.assertRaises(InvalidArtifact) as ctx:
            validate_artifact(result["artifact"], expected_identity=other["payload"])
        self.assertTrue(any("identity" in problem for problem in ctx.exception.problems))
        validate_artifact(result["artifact"],
                          expected_identity=result["manifest"]["identity"])

    def test_interrupted_publication_cannot_replace_or_shadow(self):
        # Learn the exact destination, then simulate a process that died after
        # creating a partial directory there (no atomic rename completed).
        probe = self.prepare()
        artifact = Path(probe["artifact"])
        shutil.rmtree(artifact)
        artifact.mkdir(parents=True)
        (artifact / "graph.json").write_text('{"nodes": []}', encoding="utf-8")
        result = self.prepare()
        self.assertEqual(result["status"], "invalid_artifact")
        self.assertEqual([path.name for path in artifact.iterdir()], ["graph.json"])
        # A staging directory full of junk is distinguishable from published data.
        junk = self.runtime / "graphs" / ".staging" / "prep-deadbeef"
        (junk / "artifact").mkdir(parents=True)
        (junk / "artifact" / "manifest.json").write_text("{}", encoding="utf-8")
        self.assertNotIn(junk, self.store.published_artifacts())
        self.assertEqual(self.store.published_artifacts(), [])

    def test_vocabulary_matches_graph_sources(self):
        result = self.prepare()
        artifact = read_artifact(result["artifact"])
        self.assertEqual(artifact["vocabulary"]["files"],
                         sorted(artifact["manifest"]["graph"]["sources"]))
        self.assertEqual(artifact["vocabulary"]["schema"], "graphify-vocabulary/1")
        self.assertEqual(artifact["vocabulary"]["labels"], ["cli", "core"])
        self.assertEqual(artifact["vocabulary"]["relations"], ["calls"])

    def test_tampered_input_metadata_is_rejected_without_expected_identity(self):
        # AM-006: the pure reader must refuse internally inconsistent
        # manifests even when the caller has no freshly computed identity.
        result = self.prepare()
        artifact = Path(result["artifact"])
        original = (artifact / "manifest.json").read_text(encoding="utf-8")

        def tampered(mutate):
            manifest = json.loads(original)
            mutate(manifest)
            (artifact / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True), encoding="utf-8")

        tampers = {
            "digest": lambda m: m["inputs"].__setitem__("digest", "0" * 64),
            "file hash": lambda m: m["inputs"]["files"][0].__setitem__(1, "f" * 64),
            "identity files": lambda m: m["identity"].__setitem__(
                "files", [["lib/core.py", "f" * 64]]),
            "identity digest": lambda m: m["identity"].__setitem__(
                "corpus_digest", "0" * 64),
            "inputs type": lambda m: m.__setitem__("inputs", "not an object"),
            "files type": lambda m: m["inputs"].__setitem__("files", "lib/core.py"),
            "absolute path": lambda m: m["inputs"]["files"][0].__setitem__(
                0, "/etc/passwd"),
        }
        for name, mutate in tampers.items():
            with self.subTest(tamper=name):
                tampered(mutate)
                self.assertTrue(check_artifact(artifact), name)
                with self.assertRaises(InvalidArtifact):
                    read_artifact(artifact)
        (artifact / "manifest.json").write_text(original, encoding="utf-8")
        validate_artifact(artifact)

        # A forged graph id with a matching directory rename still disagrees
        # with the id recomputed from the stored identity payload.
        manifest = json.loads(original)
        manifest["graph_id"] = "g-" + "0" * 40
        forged = artifact.parent / manifest["graph_id"]
        artifact.rename(forged)
        try:
            (forged / "manifest.json").write_text(
                json.dumps(manifest, sort_keys=True), encoding="utf-8")
            self.assertTrue(check_artifact(forged))
            with self.assertRaises(InvalidArtifact):
                read_artifact(forged)
        finally:
            forged.rename(artifact)
            (artifact / "manifest.json").write_text(original, encoding="utf-8")
        validate_artifact(artifact)


class WorkingScanTests(StorageCase):
    def prepared(self):
        result = self.prepare()
        folder = Folder(self.repo)
        return result, folder, working_state(folder, result["manifest"])

    def test_scan_matches_export_corpus_unchanged(self):
        result, folder, state = self.prepared()
        self.assertEqual(state["status"], "match")
        self.assertEqual(state["digest"], result["manifest"]["inputs"]["digest"])
        self.assertEqual(state["inputs"]["files"], result["manifest"]["inputs"]["files"])

    def test_scan_detects_additions_deletions_changes_and_ignores_noise(self):
        result, folder, state = self.prepared()
        (self.repo / "ignored.log").write_text("noise\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
        state = working_state(folder, result["manifest"])
        self.assertEqual(state["status"], "match")  # ignored untracked file omitted

        (self.repo / "lib" / "new.py").write_text("new = 1\n", encoding="utf-8")
        (self.repo / "tools" / "cli.py").write_text(CLI_PY + "\n# drift\n", encoding="utf-8")
        state = working_state(folder, result["manifest"])
        self.assertEqual(state["status"], "changed")
        self.assertEqual(state["added"], ["lib/new.py"])
        self.assertEqual(state["changed"], ["tools/cli.py"])

        (self.repo / "lib" / "core.py").unlink()
        state = working_state(folder, result["manifest"])
        self.assertEqual(state["removed"], ["lib/core.py"])

        (self.repo / "lib" / "new.py").rename(self.repo / "lib" / "moved.py")
        state = working_state(folder, result["manifest"])
        self.assertEqual(state["added"], ["lib/moved.py"])
        self.assertEqual(state["removed"], ["lib/core.py"])

    def test_scan_preserves_tracked_but_ignored_files(self):
        (self.repo / "generated.py").write_text("generated = 1\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("generated.py\n", encoding="utf-8")
        git(self.repo, "add", ".gitignore", "-f", "generated.py")
        git(self.repo, "commit", "-qm", "track generated marker")
        result = self.prepare()
        self.assertIn("generated.py",
                      [path for path, _ in result["manifest"]["inputs"]["files"]])
        folder = Folder(self.repo)
        self.assertEqual(working_state(folder, result["manifest"])["status"], "match")
        # An edit to the tracked-but-ignored file is still detected.
        (self.repo / "generated.py").write_text("generated = 2\n", encoding="utf-8")
        state = working_state(folder, result["manifest"])
        self.assertEqual(state["status"], "changed")
        self.assertEqual(state["changed"], ["generated.py"])

    def test_scan_scope_matches_subfolder_manifest(self):
        (self.repo / "other").mkdir()
        (self.repo / "other" / "misc.py").write_text(OTHER_PY, encoding="utf-8")
        git(self.repo, "add", "other")
        git(self.repo, "commit", "-qm", "unrelated")
        result = self.store.prepare(Folder(self.repo / "lib"))
        folder = Folder(self.repo / "lib")
        state = working_state(folder, result["manifest"])
        self.assertEqual(state["status"], "match")
        self.assertEqual([path for path, _ in state["inputs"]["files"]], ["core.py"])
        (self.repo / "other" / "misc.py").write_text(OTHER_PY + "\n# drift\n", encoding="utf-8")
        self.assertEqual(working_state(folder, result["manifest"])["status"], "match")


class RealBuildTestsMixin:
    """Real Graphify builds, generated once per interpreter.

    Overrides the fixture's fake toolchain/builder so the store probes the
    real adapter and runs real extractions with this class's interpreter.
    """

    def new_store(self, **kwargs):
        kwargs.pop("toolchain", None)
        kwargs.pop("builder", None)
        return GraphStore(
            self.runtime,
            GraphifySettings(enabled=True, python=self.GRAPHIFY_PYTHON),
            **kwargs,
        )

    def test_real_tiny_graphify_build_publishes_valid_artifact(self):
        result = self.prepare()
        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["reused"])
        manifest = result["manifest"]
        self.assertEqual(manifest["build"]["graphify_version"], self.GRAPHIFY_VERSION)
        self.assertIn(manifest["build"]["graphify_version"],
                      graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS)
        self.assertEqual(manifest["build"]["model_usage"], "none")
        self.assertGreater(manifest["graph"]["node_count"], 0)
        self.assertEqual(manifest["graph"]["format"], "raw-edges")
        self.assertEqual(manifest["graph"]["sources"], ["lib/core.py", "tools/cli.py"])
        artifact = read_artifact(result["artifact"])
        node = next(node for node in artifact["graph"]["nodes"]
                    if node["id"] == "lib_core_helper")
        self.assertEqual(node["source_file"], "lib/core.py")
        validate_artifact(result["artifact"])
        # Preparing again reuses the immutable artifact without rebuilding.
        (self.repo / "README.md").write_text("doc change only\n", encoding="utf-8")
        again = self.prepare()
        self.assertTrue(again["reused"])
        self.assertEqual(again["graph_id"], result["graph_id"])

    def test_real_identity_toolchain_matches_installed_distribution(self):
        result = self.prepare()
        identity = result["manifest"]["identity"]["toolchain"]
        self.assertEqual(identity["version"], self.GRAPHIFY_VERSION)
        self.assertIn(identity["version"], graph_adapter.SUPPORTED_GRAPHIFY_VERSIONS)
        self.assertIn(".py", identity["code_extensions"])
        self.assertTrue(identity["package_digest"])
        dependencies = dict(identity["dependencies"])
        self.assertEqual(dependencies["networkx"], "3.7")
        self.assertIn("tree-sitter", dependencies)
        self.assertEqual(working_state(Folder(self.repo), result["manifest"])["status"],
                         "match")

    def test_real_oversized_file_is_skipped_not_parsed(self):
        # AM-002: an oversized source file is reported as skipped coverage and
        # never reaches the parser, so the remaining corpus builds.
        (self.repo / "big.py").write_text("big = 1\n" * 300, encoding="utf-8")  # ~2 KiB
        store = self.new_store(max_file_bytes=1024)
        result = store.prepare(Folder(self.repo))
        self.assertEqual(result["status"], "ready")
        sources = result["manifest"]["graph"]["sources"]
        self.assertNotIn("big.py", sources)
        self.assertEqual(sorted(sources), ["lib/core.py", "tools/cli.py"])
        self.assertEqual(result["coverage"]["skipped_oversized"], 1)
        self.assertEqual(result["manifest"]["coverage"]["skipped"]["oversized"]["paths"],
                         ["big.py"])
        validate_artifact(result["artifact"])

    def test_real_graphifyignore_change_cannot_diverge_from_admitted_corpus(self):
        # AM-005: extractor configuration in the source tree (.graphifyignore)
        # is not part of the admitted corpus, so a cached graph can never
        # disagree with a fresh extraction of that corpus.
        first = self.prepare()
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["manifest"]["graph"]["sources"],
                         ["lib/core.py", "tools/cli.py"])
        (self.repo / ".graphifyignore").write_text("tools/\n", encoding="utf-8")
        second = self.prepare()
        self.assertEqual(second["status"], "ready")
        self.assertTrue(second["reused"])
        self.assertEqual(second["graph_id"], first["graph_id"])
        # Forcing a rebuild while the ignore file is present must still
        # extract exactly the admitted corpus, never a subset of it.
        (self.repo / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        third = self.prepare()
        self.assertEqual(third["status"], "ready")
        self.assertFalse(third["reused"])
        sources = third["manifest"]["graph"]["sources"]
        self.assertEqual(sorted(sources), ["lib/core.py", "tools/cli.py"])
        # A direct fresh extraction of exactly that admitted corpus agrees.
        corpus = self.dir / "fresh-corpus"
        (corpus / "lib").mkdir(parents=True)
        (corpus / "lib" / "core.py").write_text(CORE_PY + "\n# drift\n", encoding="utf-8")
        (corpus / "tools").mkdir()
        (corpus / "tools" / "cli.py").write_text(CLI_PY, encoding="utf-8")
        (self.dir / ".svn").mkdir()  # same hermetic ceiling as preparation
        adapter = GraphifyAdapter(python=self.GRAPHIFY_PYTHON)
        summary = adapter.extract(corpus, self.dir / "fresh-out")
        self.assertEqual(sorted(summary["sources"]), sorted(sources))

    def test_real_extraction_ignores_ignore_files_above_runtime_staging(self):
        # Audit finding (AM-005 parent leak): the installed extractor honors
        # .gitignore/.graphifyignore files from every ancestor directory of
        # its scan root up to the nearest VCS root. Ignore files placed next
        # to the runtime (ancestors of controller staging) must not be able
        # to change what a build extracts.
        (self.dir / ".graphifyignore").write_text("tools/\n", encoding="utf-8")
        (self.dir / ".gitignore").write_text("lib/\n", encoding="utf-8")
        result = self.prepare()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["manifest"]["graph"]["sources"],
                         ["lib/core.py", "tools/cli.py"])
        validate_artifact(result["artifact"])


# One class per interpreter from GRAPHIFY_TEST_PYTHONS (default: the
# configured interpreter); the class names carry the graphifyy version.
globals().update(graphify_versions.versioned_test_classes(
    "RealBuildTests", RealBuildTestsMixin, StorageCase))


if __name__ == "__main__":
    unittest.main()
