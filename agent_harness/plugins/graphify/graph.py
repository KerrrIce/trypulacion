"""Controller-owned graph storage and content identity (stage 2).

Implements the storage half of the Graphify integration plan
(docs/plans/GRAPHIFY_INTEGRATION_PLAN.md). The controller — never a worker —
captures an exact harness snapshot of the indexed scope, exports it into
controller staging, computes a content identity over the admitted code inputs,
builds a graph through the stage-1 adapter and publishes it atomically under

    <runtime>/graphs/<repository-id>/<scope-id>/<graph-id>/
        manifest.json   controller manifest (identity, binding, coverage)
        graph.json      the immutable Graphify graph (scope-relative citations)
        vocabulary.json derived label/file/relation vocabulary

Identities stay separate: *repository* (Git common dir), *worktree* (checkout
root) and *scope* (the explicit folder, relative to the worktree root) are all
recorded independently, and only repository + scope + indexed corpus +
extraction policy + toolchain identity feed the graph id. Two snapshots whose
indexed corpus is identical — for example a docs-only edit — reuse one
artifact while keeping their own exact snapshot/tree bindings.

Everything here is deliberately split into pure functions (admitted-input
manifests, identity, artifact validation, working-tree comparison) plus one
``GraphStore`` controller type, so stage 3's read-only query helper can
validate and read published artifacts without a ``Store`` or write authority.
No CLI, Pi tool or workflow integration lives in this module yet.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import posixpath
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import adapter
from ... import sandbox
from ...folder import Folder, FolderBusy, git_paths, run_git, repository_identity
from ...graph_config import GraphConfigError, GraphifySettings, parse_graphify
from ...graph_support import EXPORTS_DIR_NAME, STAGE_BINDING_SCHEMA, remove_frozen_tree
from .adapter import (
    SUPPORTED_GRAPHIFY_VERSIONS,
    ExtractionError,
    GraphifyAdapter,
    GraphifyError,
    GraphifyTimeout,
    GraphifyUnavailable,
    GraphifyUnsupported,
)

graph_adapter = adapter

__all__ = [
    "DEFAULT_EXCLUDED_DIRS",
    "DEFAULT_EXCLUDED_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "GraphConfigError",
    "GraphStore",
    "GraphifySettings",
    "InvalidArtifact",
    "BINDING_CONTEXTS",
    "BINDING_SCHEMA",
    "BINDINGS_DIR_NAME",
    "MANIFEST_SCHEMA",
    "RETENTION_SCHEMA",
    "TRASH_DIR_NAME",
    "USAGE_DIR_NAME",
    "VOCABULARY_SCHEMA",
    "adapter_identity",
    "admitted_inputs",
    "binding_id",
    "binding_summary",
    "build_binding",
    "check_artifact",
    "compare_inputs",
    "compute_identity",
    "identity_graph_id",
    "parse_graphify",
    "policy_document",
    "read_artifact",
    "repository_identity",
    "retention_plan",
    "stage_export_dir",
    "staging_area",
    "validate_artifact",
    "working_inputs",
    "working_state",
]

#: Controller manifest schema of a published artifact.
MANIFEST_SCHEMA = "agent-manager-graph/1"
SUPPORTED_MANIFEST_SCHEMAS = (MANIFEST_SCHEMA,)
#: Schema of the derived vocabulary sidecar.
VOCABULARY_SCHEMA = "graphify-vocabulary/1"
#: Schema of a controller binding document (stage 3): the record that ties
#: one preparation to one published artifact for one call or query context.
BINDING_SCHEMA = "agent-manager-graph-binding/1"
#: The two query contexts a binding can name: an interactive/implementation
#: checkout that may drift (checked against the working tree at query time)
#: or an immutable review export that cannot.
BINDING_CONTEXTS = ("working_tree", "immutable_export")
#: Bindings live beside the published artifacts under the runtime.
BINDINGS_DIR_NAME = "bindings"
#: Schema of the retention plan (A1): the one decision function the dry-run
#: preview prints and — from stage A2 on — the real prune executes, so the
#: preview is exactly what a real run deletes.
RETENTION_SCHEMA = "agent-manager-graph-retention/2"
#: The binding record's schema is graph_support.STAGE_BINDING_SCHEMA (the
#: one on-disk-format source maintenance and this plugin share).
#: Stage bindings live under the runtime's graphs directory, one file per
#: accepted-stage refresh task (rewritten when that task refreshes again).
STAGE_BINDINGS_DIR_NAME = "stage-bindings"
#: Schema of the identity payload hashed into a graph id.
IDENTITY_SCHEMA = "graph-identity/1"
#: Schema of the admitted input manifest (also stored inside the manifest).
INPUTS_SCHEMA = "graph-inputs/1"
#: Schema of the extraction policy document hashed into the identity.
POLICY_SCHEMA = "graph-policy/1"

GRAPHS_DIR_NAME = "graphs"
STAGING_DIR_NAME = ".staging"
#: Per-artifact last-use stamps (A1): ``<runtime>/graphs/.usage/<graph_id>``,
#: written under the artifact lock on every ready preparation, so a prune can
#: honour the recent-use rule after ``prepare`` has released its lock.
USAGE_DIR_NAME = ".usage"
#: Where a real prune (A2) renames artifacts before removing them; leftover
#: entries are always listed for deletion.
TRASH_DIR_NAME = ".trash"
#: Repository locks share the runtime ``locks/`` directory with worker calls,
#: so graph preparation serializes against every other harness call on the
#: repository. Per-artifact build locks live separately under
#: ``<runtime>/graphs/.locks``.
REPO_LOCKS_DIR_NAME = "locks"
ARTIFACT_LOCKS_DIR_NAME = ".locks"

#: Directories never indexed, at any depth of the exported scope: version
#: control state, dependency/vendor trees, caches, build output, controller
#: state, previously generated graphs and test-fixture output. The exact set is
#: hashed into the extraction policy, so changing it changes every graph id.
DEFAULT_EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".pi", ".claude", ".codex", ".trypulacion", ".agent-manager",
    ".runtime", ".test-tmp", ".graphify",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    ".hypothesis", ".ipynb_checkpoints",
    "node_modules", "vendor", "vendors", "site-packages", "dist-packages",
    ".venv", "venv",
    "build", "dist", "target", "coverage", "htmlcov", "graphify-out",
})

#: Setup/plugin bookkeeping files never indexed, by name at any depth.
#: Audited against `setup-dev-repo` (Harness/dev-repo): it writes exactly
#: `.dev-repo.json` plus `.claude/`, `.codex/` and `.pi/` trees into a
#: repository; project-level `.agents/` skill links are not among them —
#: skill links target `~/.agents/skills/` (home) or the already-excluded
#: `.claude/skills/` / `.codex/skills/`, and the Superpowers plan forbids
#: shared project `.agents/skills/` links — so `.agents` is deliberately
#: NOT excluded here. The set is hashed into the extraction policy.
DEFAULT_EXCLUDED_FILES = frozenset({".dev-repo.json"})

#: Directory inside a preparation staging dir holding the materialized
#: corpus the builder receives (only the admitted files, at their
#: scope-relative paths).
CORPUS_DIR_NAME = "corpus"
#: Empty VCS marker created next to the corpus (inside the preparation
#: staging dir). See ``GraphStore._materialize_corpus`` for why.
CORPUS_CEILING_MARKER = ".svn"
#: One indexed source file larger than this is reported as skipped, not parsed.
DEFAULT_MAX_FILE_BYTES = 1_048_576

#: Entries kept per skipped-coverage list; counts are always exact.
LISTED = 50

class InvalidArtifact(Exception):
    """A published (or staged) graph artifact failed validation."""

    def __init__(self, problems):
        self.problems = [str(problem) for problem in problems]
        super().__init__("; ".join(self.problems) or "invalid graph artifact")


# --------------------------------------------------------------------------
# Optional profile configuration
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Pure helpers: hashing, admitted inputs, identity
# --------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


#: The keys a controller-created export record must carry (Task 7a), and the
#: optional enrichment facts a live preparation adds (repository roots and
#: capture time) so `GraphStore.prepare` keeps its richer binding.
EXPORT_RECORD_REQUIRED_KEYS = ("repository_id", "scope", "snapshot", "tree",
                               "export_path", "manifest")
EXPORT_RECORD_OPTIONAL_KEYS = ("captured_at", "repository_root", "common_dir",
                               "worktree_root", "git_dir", "scope_path")


def export_content_manifest(export: Path) -> dict[str, str]:
    """``{relative path: sha256}`` over every regular file under ``export``.

    The controller computes it right after writing an export (under the
    brief repository lock) and hands it to :meth:`GraphStore.prepare_export`,
    which refuses to build from an export that no longer matches it.
    Symlinks are never hashed; :func:`verify_export_content` checks them
    separately.
    """
    export = Path(export)
    manifest = {}
    for directory, _directories, files in os.walk(export, followlinks=False):
        for name in sorted(files):
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            manifest[path.relative_to(export).as_posix()] = file_sha256(path)
    return manifest


def verify_export_content(export: Path, manifest: dict) -> str | None:
    """Why ``export`` does not match ``manifest`` (relative path to sha256),
    or None when it does.

    Every regular file must be listed with its exact content hash, no listed
    file may be missing, and no symlink anywhere in the export may resolve
    outside it — a planted link is the classic way to make a "read-only
    export" reach the live filesystem. In-export symlinks are tolerated
    (the admission scan skips them; git legitimately stores them)."""
    export = Path(export)
    export_real = Path(os.path.realpath(export))
    if not isinstance(manifest, dict):
        return "the export manifest must map relative paths to sha256 digests"
    listed = set()
    for key, value in manifest.items():
        if not isinstance(key, str) or not key or key.startswith("/") \
                or any(part in ("", ".", "..") for part in key.split("/")):
            return f"the export manifest key is not a safe relative path: {key!r}"
        if not isinstance(value, str) or len(value) != 64 \
                or any(character not in "0123456789abcdef" for character in value):
            return f"the export manifest digest is not a sha256 hex string: {key}"
        listed.add(key)
    found = set()
    for directory, directories, files in os.walk(export, followlinks=False):
        base = Path(directory)
        for name in (*directories, *files):
            path = base / name
            if not path.is_symlink():
                continue
            target = Path(os.path.realpath(path))
            if not (target == export_real or export_real in target.parents):
                return (f"the export contains a symlink pointing outside it: "
                        f"{path.relative_to(export).as_posix()} -> {target}")
        for name in files:
            path = base / name
            if path.is_symlink():
                continue
            if not path.is_file():
                return (f"the export contains an unsupported entry: "
                        f"{path.relative_to(export).as_posix()}")
            relative = path.relative_to(export).as_posix()
            if relative not in manifest:
                return f"the export holds a file its manifest does not list: {relative}"
            found.add(relative)
    missing = sorted(listed - found)
    if missing:
        return f"the export is missing manifest-listed files: {', '.join(missing[:5])}"
    for relative in sorted(found):
        if file_sha256(export / relative) != manifest[relative]:
            return f"the export file no longer matches its manifest digest: {relative}"
    return None


def _listed(paths, limit=LISTED):
    return {"paths": sorted(paths)[:limit], "count": len(paths)}


def _normalize(path_text: str) -> str:
    return posixpath.normpath((path_text or "").replace("\\", "/"))


def _relative_parts(path: Path):
    return [part for part in path.parts if part not in (".",)]


def admitted_inputs(
    scope_dir: Path,
    *,
    code_extensions,
    excluded_dirs=DEFAULT_EXCLUDED_DIRS,
    excluded_files=DEFAULT_EXCLUDED_FILES,
    max_file_bytes=DEFAULT_MAX_FILE_BYTES,
) -> dict:
    """Sorted manifest of admitted code inputs under an exported scope.

    Pure: reads the directory tree, hashes regular files whose extension the
    installed parser indexes, prunes excluded directories and setup
    bookkeeping files, and reports every other file as skipped coverage.
    Paths are POSIX and relative to the scope, so the manifest — and any
    identity built on it — survives relocating the export.
    """
    scope_dir = Path(scope_dir)
    extensions = {ext.lower() for ext in code_extensions}
    excluded = frozenset(excluded_dirs)
    bookkeeping = frozenset(excluded_files)
    files, skipped_symlinks, oversized = [], [], []
    unsupported = {}
    excluded_dirs_seen = []
    excluded_files_seen = []
    if not scope_dir.is_dir():
        return _inputs_result(files, unsupported, oversized, skipped_symlinks,
                              excluded_dirs_seen, excluded_files_seen, scope_dir)

    def walk(directory: Path, prefix: str):
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            skipped_symlinks.append(prefix or ".")
            return
        for entry in entries:
            relative = f"{prefix}{entry.name}"
            if entry.is_symlink():
                skipped_symlinks.append(relative)
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in excluded or Path(relative).as_posix() in excluded:
                    excluded_dirs_seen.append(relative)
                    continue
                walk(Path(entry.path), relative + "/")
                continue
            if entry.name in excluded:
                excluded_dirs_seen.append(relative)
                continue
            if entry.name in bookkeeping:
                excluded_files_seen.append(relative)
                continue
            extension = Path(entry.name).suffix.lower()
            if extension not in extensions:
                unsupported[extension or "(none)"] = unsupported.get(extension or "(none)", 0) + 1
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
            except OSError:
                skipped_symlinks.append(relative)
                continue
            if size > max_file_bytes:
                oversized.append(relative)
                continue
            files.append([relative, file_sha256(Path(entry.path))])

    walk(scope_dir, "")
    return _inputs_result(files, unsupported, oversized, skipped_symlinks,
                          excluded_dirs_seen, excluded_files_seen, scope_dir)


def _inputs_result(files, unsupported, oversized, skipped_symlinks,
                   excluded_dirs_seen, excluded_files_seen, scope_dir) -> dict:
    files.sort()
    return {
        "schema": INPUTS_SCHEMA,
        "files": files,
        "digest": corpus_digest(files),
        "counts": {
            "indexed_files": len(files),
            "indexed_bytes": sum(
                (Path(scope_dir / path).stat().st_size for path, _ in files), 0
            ) if files else 0,
            "skipped_unsupported": sum(unsupported.values()),
            "skipped_unsupported_extensions": len(unsupported),
            "skipped_oversized": len(oversized),
            "skipped_symlinks": len(skipped_symlinks),
            "excluded_directories": len(excluded_dirs_seen),
            "excluded_files": len(excluded_files_seen),
        },
        "skipped": {
            "unsupported_by_extension": dict(sorted(unsupported.items())),
            "oversized": _listed(oversized),
            "symlinks": _listed(skipped_symlinks),
            "excluded_directories": _listed(excluded_dirs_seen),
            "excluded_files": _listed(excluded_files_seen),
        },
    }


def working_inputs(
    folder: Folder,
    *,
    code_extensions,
    scope=None,
    excluded_dirs=DEFAULT_EXCLUDED_DIRS,
    excluded_files=DEFAULT_EXCLUDED_FILES,
    max_file_bytes=DEFAULT_MAX_FILE_BYTES,
) -> dict:
    """Admitted inputs of a mutable checkout, matching the snapshot corpus.

    Enumerates exactly what ``Folder.snapshot`` admits — tracked files
    (including tracked-but-ignored ones) plus untracked files no ignore rule
    hides — limited to the scope, then applies the same admission policy as
    :func:`admitted_inputs`. Files missing from disk are reported as deleted
    rather than silently dropped, so a comparison can distinguish a clean
    match from a scan that could not see the corpus.
    """
    folder = folder if isinstance(folder, Folder) else Folder(folder)
    scope = folder.relative if scope is None else posixpath.normpath(scope)
    prefix = "" if scope == "." else scope + "/"
    excluded = frozenset(excluded_dirs)
    bookkeeping = frozenset(excluded_files)
    extensions = {ext.lower() for ext in code_extensions}
    tracked = git_paths(folder.root, "ls-files", "-z")
    others = git_paths(folder.root, "ls-files", "--others", "--exclude-standard", "-z")
    files, missing, skipped_symlinks, oversized = [], [], [], []
    unsupported = {}

    for path in sorted(set(tracked) | set(others)):
        if not path.startswith(prefix) or (prefix and path == scope):
            continue
        relative = path[len(prefix):]
        parts = _relative_parts(Path(relative))
        if any(part in excluded for part in parts[:-1]) or (parts and parts[-1] in excluded):
            continue
        if parts and parts[-1] in bookkeeping:
            continue
        extension = Path(path).suffix.lower()
        if extension not in extensions:
            unsupported[extension or "(none)"] = unsupported.get(extension or "(none)", 0) + 1
            continue
        full = folder.root / path
        if not full.is_symlink() and not full.is_file():
            missing.append(relative)
            continue
        if full.is_symlink():
            skipped_symlinks.append(relative)
            continue
        if full.stat().st_size > max_file_bytes:
            oversized.append(relative)
            continue
        files.append([relative, file_sha256(full)])

    files.sort()
    return {
        "schema": INPUTS_SCHEMA,
        "files": files,
        "digest": corpus_digest(files),
        "counts": {
            "indexed_files": len(files),
            "skipped_unsupported": sum(unsupported.values()),
            "skipped_unsupported_extensions": len(unsupported),
            "skipped_oversized": len(oversized),
            "skipped_symlinks": len(skipped_symlinks),
            "missing_on_disk": len(missing),
        },
        "skipped": {
            "unsupported_by_extension": dict(sorted(unsupported.items())),
            "oversized": _listed(oversized),
            "symlinks": _listed(skipped_symlinks),
            "missing_on_disk": _listed(missing),
        },
        "scope": scope,
    }


def corpus_digest(files) -> str:
    """Digest over the sorted ``(path, sha256)`` input manifest."""
    digest = hashlib.sha256()
    for path, sha in sorted(files):
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha.encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def compare_inputs(base: dict, current: dict) -> dict:
    """Compare an artifact's stored input manifest with a fresh scan."""
    base_files = dict(base.get("files") or [])
    current_files = dict(current.get("files") or [])
    added = sorted(set(current_files) - set(base_files))
    removed = sorted(set(base_files) - set(current_files))
    changed = sorted(
        path for path in set(base_files) & set(current_files)
        if base_files[path] != current_files[path]
    )
    matched = not (added or removed or changed) and base.get("digest") == current.get("digest")
    return {
        "status": "match" if matched else "changed",
        "added": added,
        "removed": removed,
        "changed": changed,
        "digest": current.get("digest"),
        "base_digest": base.get("digest"),
    }


def working_state(folder: Folder, manifest: dict, **scan_options) -> dict:
    """Freshness of a published graph against a mutable checkout.

    Reads the artifact manifest's own scope, extension set and admission
    policy, so a caller never has to reconstruct them. Pure read: no snapshot
    is created and nothing is written.
    """
    identity = manifest.get("identity") or {}
    toolchain = identity.get("toolchain") or {}
    policy = manifest.get("policy") or manifest.get("identity", {}).get("policy") or {}
    current = working_inputs(
        folder,
        code_extensions=toolchain.get("code_extensions") or [".py"],
        scope=(manifest.get("scope") or {}).get("relative"),
        excluded_dirs=tuple(policy.get("excluded_directories") or DEFAULT_EXCLUDED_DIRS),
        excluded_files=tuple(policy.get("excluded_files") or DEFAULT_EXCLUDED_FILES),
        max_file_bytes=policy.get("max_file_bytes") or DEFAULT_MAX_FILE_BYTES,
        **scan_options,
    )
    comparison = compare_inputs(manifest.get("inputs") or {}, current)
    uncertain = bool(current["counts"]["missing_on_disk"]) and comparison["status"] == "match"
    return {**comparison, "inputs": current,
            "status": "uncertain" if uncertain else comparison["status"]}


def policy_document(excluded_dirs=DEFAULT_EXCLUDED_DIRS,
                    excluded_files=DEFAULT_EXCLUDED_FILES,
                    max_file_bytes=DEFAULT_MAX_FILE_BYTES) -> dict:
    """The extraction-relevant policy hashed into graph identity."""
    return {
        "schema": POLICY_SCHEMA,
        "mode": "code-only",
        "cluster": False,
        "backend": "none",
        "model_usage": "none",
        "cli": "extract --code-only --no-cluster",
        "excluded_directories": sorted(excluded_dirs),
        "excluded_files": sorted(excluded_files),
        "max_file_bytes": max_file_bytes,
    }


def adapter_identity() -> dict:
    """Identity of the stage-1 adapter: its exact source bytes."""
    source = Path(graph_adapter.__file__).read_bytes()
    return {"sha256": _sha256_bytes(source), "module": "agent_harness.graph_adapter"}


def identity_graph_id(payload) -> str | None:
    """The graph id an identity payload hashes to, or ``None`` if unhashable.

    Factored out of :func:`compute_identity` so a stored manifest's id can be
    recomputed from its own identity payload by the pure reader.
    """
    if not isinstance(payload, dict):
        return None
    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return "g-" + _sha256_bytes(canonical)[:40]


def compute_identity(*, repository: str, scope: str, inputs: dict, policy: dict,
                     toolchain: dict, adapter: dict) -> dict:
    """Content identity of a graph: corpus + scope + policy + toolchain.

    The payload holds no absolute paths (repository and worktree enter as
    opaque ids, paths are scope-relative), so the same indexed corpus yields
    the same graph id wherever the export was staged.
    """
    payload = {
        "schema": IDENTITY_SCHEMA,
        "repository": repository,
        "scope": scope,
        "corpus_digest": inputs["digest"],
        "files": inputs["files"],
        "policy": policy,
        "toolchain": toolchain,
        "adapter": adapter,
    }
    return {"graph_id": identity_graph_id(payload), "payload": payload}


def scope_directory_name(scope: str) -> str:
    """Filesystem-safe directory for a scope path ('.' for the worktree root)."""
    if scope in (".", "", "/"):
        return "_root"
    parts = []
    for part in _relative_parts(Path(scope)):
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in part)
        parts.append(safe or "_")
    return "/".join(parts)


# --------------------------------------------------------------------------
# Bindings (stage 3)
# --------------------------------------------------------------------------


def binding_id(graph_id: str, snapshot: str, scope: str, context: str) -> str:
    """Id of a binding document: graph + exact snapshot + scope + context.

    Deliberately independent of ``captured_at`` and of the query limits, so
    re-preparing an identical state rewrites the same binding file with
    identical content instead of accumulating near-duplicate records.
    """
    payload = "\0".join((str(graph_id), str(snapshot), str(scope), str(context)))
    return "b-" + _sha256_bytes(payload.encode("utf-8"))[:16]


def build_binding(result: dict, settings: GraphifySettings,
                  context: str = "working_tree") -> dict:
    """Build a versioned binding document from a ``ready`` prepare result.

    Pure: the document is fully determined by the preparation result, the
    controller settings (query limits and the operator interpreter path) and
    the caller-chosen context. ``context`` is ``'working_tree'`` for an
    interactive or implementation checkout (freshness is re-checked at query
    time) and ``'immutable_export'`` for a review export. Raises
    :class:`ValueError` for anything but a well-formed ``ready`` result; this
    is controller-side input, not untrusted query input.
    """
    if context not in BINDING_CONTEXTS:
        raise ValueError(f"unknown binding context: {context!r}")
    if not isinstance(result, dict) or result.get("status") != "ready":
        raise ValueError("build_binding needs a 'ready' prepare result")
    if not isinstance(settings, GraphifySettings):
        raise ValueError("settings must be GraphifySettings")
    preparation = result.get("binding") or {}
    identity = result.get("identity") or (result.get("manifest") or {}).get("identity") or {}
    repository = preparation.get("repository") or {}
    worktree = preparation.get("worktree") or {}
    scope = preparation.get("scope") or {}
    toolchain = identity.get("toolchain") or {}
    fields = {
        "graph_id": result.get("graph_id"),
        "artifact": result.get("artifact"),
        "repository.id": repository.get("id"),
        "worktree.root": worktree.get("root"),
        "scope.relative": scope.get("relative"),
        "scope.path": scope.get("path"),
        "snapshot": preparation.get("snapshot"),
        "tree": preparation.get("tree"),
        "captured_at": preparation.get("captured_at"),
        "corpus_digest": identity.get("corpus_digest"),
        "toolchain.version": toolchain.get("version"),
    }
    missing = sorted(name for name, value in fields.items() if value in (None, ""))
    if missing:
        raise ValueError(f"prepare result is missing binding fields: {', '.join(missing)}")
    document = {
        "schema": BINDING_SCHEMA,
        "graph_id": fields["graph_id"],
        "artifact": fields["artifact"],
        "repository": {"id": repository["id"], "root": repository.get("root"),
                       "common_dir": repository.get("common_dir")},
        "worktree": {"root": worktree["root"]},
        "scope": {"relative": scope["relative"], "path": scope["path"]},
        "snapshot": preparation["snapshot"],
        "tree": preparation["tree"],
        "captured_at": preparation["captured_at"],
        "corpus_digest": fields["corpus_digest"],
        "toolchain_version": toolchain["version"],
        "context": context,
        "query_limits": {
            "budget_tokens": settings.query_budget_tokens,
            "max_bytes": settings.query_max_bytes,
            "timeout_seconds": settings.query_timeout_seconds,
        },
        "python": settings.python,
    }
    document["binding_id"] = binding_id(
        document["graph_id"], document["snapshot"],
        document["scope"]["relative"], context)
    return document


def binding_summary(binding: dict) -> dict:
    """Small identity excerpt of a binding, for embedding in results."""
    return {
        "id": binding.get("binding_id"),
        "snapshot": binding.get("snapshot"),
        "tree": binding.get("tree"),
        "scope": (binding.get("scope") or {}).get("relative"),
        "context": binding.get("context"),
    }


# --------------------------------------------------------------------------
# Pure helpers: vocabulary, validation
# --------------------------------------------------------------------------


def graph_sources(graph: dict) -> set[str]:
    sources = set()
    for record in (graph.get("nodes") or []) + (graph.get("edges") or graph.get("links") or []):
        if isinstance(record, dict) and record.get("source_file"):
            sources.add(_normalize(record["source_file"]))
    return sources


def detect_format(graph: dict) -> str | None:
    if isinstance(graph.get("links"), list):
        return "node-link"
    if isinstance(graph.get("edges"), list):
        return "raw-edges"
    return None


def validate_graph_shape(graph) -> list[str]:
    """Structural problems of a graph document (no I/O)."""
    problems = []
    if not isinstance(graph, dict):
        return ["graph is not a JSON object"]
    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        problems.append("graph 'nodes' must be a non-empty list")
        nodes = nodes if isinstance(nodes, list) else []
    ids = set()
    for node in nodes:
        if not isinstance(node, dict):
            problems.append("graph node entries must be objects")
            continue
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            problems.append("every graph node needs a non-empty string id")
            continue
        if node_id in ids:
            problems.append(f"duplicate node id in graph: {node_id}")
        ids.add(node_id)
        source_file = node.get("source_file") or ""
        if source_file:
            normalized = _normalize(source_file)
            if normalized.startswith("/") or ".." in _relative_parts(Path(normalized)):
                problems.append(
                    f"node {node_id} cites a source path outside the indexed scope: {source_file!r}")
    edges = graph.get("edges") if isinstance(graph.get("edges"), list) else graph.get("links")
    if not isinstance(edges, list):
        problems.append("graph has neither an 'edges' nor a 'links' list")
        edges = []
    for edge in edges:
        if not isinstance(edge, dict):
            problems.append("graph edge entries must be objects")
            continue
        for endpoint in ("source", "target"):
            if edge.get(endpoint) not in ids:
                problems.append(f"graph edge references missing node {edge.get(endpoint)!r}")
        source_file = edge.get("source_file") or ""
        if source_file:
            normalized = _normalize(source_file)
            if normalized.startswith("/") or ".." in _relative_parts(Path(normalized)):
                problems.append(
                    f"edge {edge.get('source')}->{edge.get('target')} cites a source path "
                    f"outside the indexed scope: {source_file!r}")
    for key in ("input_tokens", "output_tokens"):
        value = graph.get(key)
        if value not in (None, 0):
            problems.append(f"code-only graph reports {key}={value}")
    return problems


def derive_vocabulary(graph: dict, graph_id: str) -> dict:
    """Deterministic label/file/relation vocabulary derived from the graph."""
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or graph.get("links") or []
    labels = sorted({node["label"] for node in nodes if isinstance(node, dict) and node.get("label")})
    relations = sorted({edge["relation"] for edge in edges if isinstance(edge, dict) and edge.get("relation")})
    files = sorted(graph_sources(graph))
    return {
        "schema": VOCABULARY_SCHEMA,
        "graph_id": graph_id,
        "labels": labels,
        "files": files,
        "relations": relations,
        "counts": {"labels": len(labels), "files": len(files), "relations": len(relations)},
    }


def _read_json_file(path: Path, label: str, problems: list):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        problems.append(f"{label} file is missing: {path.name}")
        return None, None
    except OSError as exc:
        problems.append(f"{label} file is unreadable: {exc}")
        return None, None
    try:
        return json.loads(raw), raw
    except ValueError as exc:
        problems.append(f"{label} is not valid JSON: {exc}")
        return None, None


def _is_sha256_hex(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(character in "0123456789abcdef" for character in value))


def _validate_manifest_inputs(manifest: dict, problems: list) -> set:
    """Structural and digest consistency of the recorded input manifest.

    Returns the normalized admitted paths (empty when the manifest is too
    malformed to trust). Wrong-typed fields become problems, never exceptions.
    """
    inputs = manifest.get("inputs")
    if not isinstance(inputs, dict):
        problems.append("manifest inputs must be an object")
        return set()
    entries = inputs.get("files")
    if not isinstance(entries, list):
        problems.append("manifest inputs.files must be a list")
        entries = None
    admitted, well_formed = set(), []
    if entries is not None:
        for entry in entries:
            if (not isinstance(entry, (list, tuple)) or len(entry) != 2
                    or not isinstance(entry[0], str) or not _is_sha256_hex(entry[1])):
                problems.append(f"manifest inputs.files entry is malformed: {entry!r}")
                continue
            relative = entry[0]
            normalized = _normalize(relative)
            if (not relative or normalized != relative or normalized.startswith("/")
                    or ".." in _relative_parts(Path(normalized))):
                problems.append("manifest inputs.files entry is not a normalized "
                                f"relative path: {relative!r}")
                continue
            admitted.add(normalized)
            well_formed.append([relative, entry[1]])
    digest = inputs.get("digest")
    if not _is_sha256_hex(digest):
        problems.append("manifest inputs.digest is not a sha256 hex digest")
    elif entries is not None and digest != corpus_digest(well_formed):
        problems.append("manifest inputs.digest does not match the recorded file hashes")
    return admitted


def _validate_manifest_identity(manifest: dict, graph_id, problems: list) -> None:
    """Cross-field consistency of identity, policy, toolchain, scope and id.

    A stored manifest must be internally consistent even when the reader has
    no freshly computed expected identity: the identity payload has to agree
    with the recorded inputs, policy, toolchain, scope and repository, and
    the graph id has to be the one that payload hashes to.
    """
    identity = manifest.get("identity")
    if not isinstance(identity, dict):
        problems.append("manifest identity must be an object")
        return
    inputs = manifest.get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    if identity.get("corpus_digest") != inputs.get("digest"):
        problems.append("identity corpus digest does not match the input manifest")
    if identity.get("files") != inputs.get("files"):
        problems.append("identity files do not match the input manifest")
    if identity.get("policy") != manifest.get("policy"):
        problems.append("identity policy does not match the manifest policy")
    if identity.get("toolchain") != manifest.get("toolchain"):
        problems.append("identity toolchain does not match the manifest toolchain")
    if isinstance(graph_id, str) and graph_id != identity_graph_id(identity):
        problems.append("graph id does not match the recorded identity payload")
    scope = manifest.get("scope")
    if not isinstance(scope, dict) or identity.get("scope") != scope.get("relative"):
        problems.append("identity scope does not match the manifest scope")
    repository = manifest.get("repository")
    if not isinstance(repository, dict) or identity.get("repository") != repository.get("id"):
        problems.append("identity repository does not match the manifest repository")


def check_artifact(artifact_dir, *, expected_identity=None) -> list[str]:
    """Validation problems of a graph artifact directory, without raising."""
    artifact_dir = Path(artifact_dir)
    problems: list[str] = []
    manifest, _ = _read_json_file(artifact_dir / "manifest.json", "manifest", problems)
    if manifest is None:
        return problems
    if not isinstance(manifest, dict):
        return ["manifest is not a JSON object"]
    if manifest.get("schema") not in SUPPORTED_MANIFEST_SCHEMAS:
        problems.append(f"unsupported manifest schema: {manifest.get('schema')!r}")
    if manifest.get("status") != "complete":
        problems.append(f"artifact is not complete: {manifest.get('status')!r}")
    graph_id = manifest.get("graph_id")
    if not isinstance(graph_id, str) or not graph_id:
        problems.append("manifest has no graph id")
    elif graph_id != artifact_dir.name:
        problems.append(f"manifest graph id {graph_id} does not match directory {artifact_dir.name}")

    graph, graph_raw = _read_json_file(artifact_dir / "graph.json", "graph", problems)
    vocabulary, vocabulary_raw = _read_json_file(artifact_dir / "vocabulary.json", "vocabulary", problems)
    if graph is None or vocabulary is None:
        return problems

    recorded = (manifest.get("graph") or {})
    if graph_raw is not None and recorded.get("sha256") != _sha256_bytes(graph_raw):
        problems.append("graph.json does not match the manifest graph hash")
    if vocabulary_raw is not None and (manifest.get("vocabulary") or {}).get("sha256") != _sha256_bytes(vocabulary_raw):
        problems.append("vocabulary.json does not match the manifest vocabulary hash")

    problems.extend(validate_graph_shape(graph))
    if isinstance(graph, dict):
        nodes, edges = graph.get("nodes") or [], graph.get("edges") if isinstance(graph.get("edges"), list) else graph.get("links")
        if recorded.get("node_count") != len(nodes or []):
            problems.append("manifest node count does not match graph.json")
        if recorded.get("edge_count") != len(edges or []):
            problems.append("manifest edge count does not match graph.json")
        detected = detect_format(graph)
        if recorded.get("format") != detected:
            problems.append(f"manifest format {recorded.get('format')!r} does not match detected {detected!r}")
        if isinstance(vocabulary, dict):
            if vocabulary.get("schema") != VOCABULARY_SCHEMA:
                problems.append("vocabulary.json has an unsupported schema")
            if graph_id and vocabulary.get("graph_id") != graph_id:
                problems.append("vocabulary.json belongs to a different graph")
            if set(vocabulary.get("files") or []) != graph_sources(graph):
                problems.append("vocabulary.json files do not match the graph sources")

    build = manifest.get("build") or {}
    if build.get("model_usage") != "none" or build.get("input_tokens") or build.get("output_tokens"):
        problems.append("artifact records model usage; code-only builds must use none")
    if build.get("mode") != "code-only":
        problems.append(f"unsupported build mode: {build.get('mode')!r}")
    toolchain = (manifest.get("identity") or {}).get("toolchain") or {}
    if build.get("graphify_version") and toolchain.get("version") and \
            build["graphify_version"] != toolchain["version"]:
        problems.append("manifest build version disagrees with the identity toolchain")

    admitted = _validate_manifest_inputs(manifest, problems)
    _validate_manifest_identity(manifest, graph_id, problems)
    if admitted:
        for source in sorted(graph_sources(graph) if isinstance(graph, dict) else []):
            if source not in admitted:
                problems.append(f"graph cites a source outside the admitted inputs: {source}")
    if expected_identity is not None:
        if manifest.get("identity") != expected_identity:
            problems.append(
                "artifact identity does not match the requested corpus, scope, "
                "policy or toolchain")
    return problems


def validate_artifact(artifact_dir, *, expected_identity=None) -> dict:
    """Return the manifest of a valid artifact or raise :class:`InvalidArtifact`."""
    problems = check_artifact(artifact_dir, expected_identity=expected_identity)
    if problems:
        raise InvalidArtifact(problems)
    return json.loads((Path(artifact_dir) / "manifest.json").read_text(encoding="utf-8"))


def read_artifact(artifact_dir, *, expected_identity=None) -> dict:
    """Validated read-only access for stage 3's query helper (no Store needed)."""
    artifact_dir = Path(artifact_dir)
    manifest = validate_artifact(artifact_dir, expected_identity=expected_identity)
    return {
        "manifest": manifest,
        "graph": json.loads((artifact_dir / "graph.json").read_text(encoding="utf-8")),
        "vocabulary": json.loads((artifact_dir / "vocabulary.json").read_text(encoding="utf-8")),
        "artifact": str(artifact_dir),
    }


# --------------------------------------------------------------------------
# Retention preview (stage 5)
# --------------------------------------------------------------------------


def _directory_size(path: Path) -> int:
    total = 0
    for entry in Path(path).rglob("*"):
        try:
            if entry.is_file() and not entry.is_symlink():
                total += entry.stat().st_size
        except OSError:
            continue
    return total


def _duration_words(seconds: float) -> str:
    """A short human phrase for a duration, for decision reasons."""
    seconds = float(seconds)
    for size, unit in ((86400.0, "day"), (3600.0, "hour"), (60.0, "minute")):
        if seconds >= size:
            value = seconds / size
            return f"{value:g} {unit}" + ("" if value == 1 else "s")
    return f"{seconds:g} seconds"


#: Job states whose graphs, bindings and archives are history, not live
#: references: everything else (running, queued, paused, ...) protects.
FINISHED_JOB_STATUSES = ("completed", "cancelled")


def _reference_protection(record, *, cutoff, older_than_days):
    """Whether one reference record protects its graph, and why (pure).

    The record contracts, gathered read-only by the CLI collector
    (:func:`agent_harness.interactive.graph_retention_references`):

    * ``job`` — ``job_id`` and the job's ``status``: protects while the job
      is neither completed nor cancelled.
    * ``stage_archive`` — the archive's ``job_id`` (from
      ``stages/<job>/NNN.json``) and that job's ``job_status`` (``None`` when
      the Store retains no such job): protects while that job is neither
      completed nor cancelled; an unknown job is history.
    * ``call`` — ``call_id``, ``active`` (the call state is one of the active
      call states) and ``ended_at`` (``finished_at``, else the status file
      mtime, else the call's ``created_at``): protects while the call is
      active or ended less than ``older_than_days`` ago (it can still be
      resumed with its pinned binding).
    * ``binding`` — ``path``, ``mtime`` and the document's ``captured_at``:
      protects while the binding (mtime, else captured_at) is newer than the
      cutoff.
    * ``stage_binding`` (Task 7b) — ``where``, ``worktree`` and ``task_id``:
      the collector adds only the NEWEST stage binding per worktree, and it
      always protects (an accepted stage's checkpoint is the graph the next
      dispatch reuses; superseded stage bindings are history and never
      reach the plan).
    * ``snapshot`` (Task 7b) — ``session_id`` and ``session_active``: a state
      snapshot protects its graph while its session is still active.
    * ``maintenance_task`` (Task 7b) — ``task_id``, ``state`` and
      ``unfinished``: an unfinished refresh task protects the graph its
      recorded refresh already holds; a settled task is history.
    """
    kind = record.get("kind")
    if kind == "job":
        job_id, status = record.get("job_id"), record.get("status")
        if status in FINISHED_JOB_STATUSES:
            return False, f"job {job_id} is {status}"
        if status is None:
            return False, f"job {job_id} has no status"
        return True, f"job {job_id} is {status}"
    if kind == "stage_archive":
        job_id, status = record.get("job_id"), record.get("job_status")
        if status is None:
            return False, f"the archive's job {job_id} is unknown (no retained job record)"
        if status in FINISHED_JOB_STATUSES:
            return False, f"the archive's job {job_id} is {status}"
        return True, f"the archive's job {job_id} is {status}"
    if kind == "call":
        call_id, state = record.get("call_id"), record.get("state")
        if record.get("active"):
            return True, f"call {call_id} is {state or 'active'}"
        ended_at = record.get("ended_at")
        if ended_at is None:
            return False, f"call {call_id} is not active and has no recorded end time"
        if cutoff is None:
            return False, f"call {call_id} ended; no age threshold was given"
        window = _duration_words(older_than_days * 86400.0)
        if ended_at > cutoff:
            return True, f"call {call_id} ended less than {window} ago"
        return False, f"call {call_id} ended more than {window} ago"
    if kind == "binding":
        name = Path(record.get("path") or record.get("where") or "?").name
        stamp = record.get("mtime")
        if stamp is None:
            stamp = record.get("captured_at")
        if stamp is None:
            return False, f"binding {name} has no usable time"
        if cutoff is None:
            return False, f"binding {name} cannot be shown to be newer than the cutoff"
        if stamp > cutoff:
            return True, f"binding {name} is newer than the cutoff"
        return False, f"binding {name} is older than the cutoff"
    if kind == "stage_binding":
        # The newest stage binding of its worktree when the references were
        # gathered: the accepted stage's checkpoint, always protected.
        return True, f"the newest stage binding of {record.get('worktree') or '?'}"
    if kind == "snapshot":
        session = record.get("session_id")
        if record.get("session_active"):
            return True, f"the state snapshot of active session {session}"
        return False, f"session {session} is no longer active"
    if kind == "maintenance_task":
        task_id, state = record.get("task_id"), record.get("state")
        if record.get("unfinished"):
            return True, f"maintenance task {task_id} is {state}"
        return False, f"maintenance task {task_id} is {state}"
    return False, f"unknown reference kind {kind!r}"


def _artifact_facts(manifest_path: Path, repository_dir: Path) -> dict:
    """One published artifact's scan facts (pure; deletes nothing)."""
    artifact_dir = manifest_path.parent
    entry = {"repository": repository_dir.name, "scope": None, "graph_id": artifact_dir.name,
             "path": str(artifact_dir), "size_bytes": _directory_size(artifact_dir),
             "created_at": None}
    manifest = None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        entry["manifest_error"] = str(exc)
    if isinstance(manifest, dict):
        entry["repository"] = (manifest.get("repository") or {}).get("id") or repository_dir.name
        entry["scope"] = (manifest.get("scope") or {}).get("relative")
        entry["graph_id"] = manifest.get("graph_id") or artifact_dir.name
        created = manifest.get("created_at")
        if isinstance(created, (int, float)) and not isinstance(created, bool):
            entry["created_at"] = float(created)
    if entry["created_at"] is None:
        try:
            entry["created_at"] = manifest_path.stat().st_mtime
        except OSError:
            entry["created_at"] = None
    return entry


def _read_last_used(runtime: Path, graph_id, created_at):
    """``last_used`` from ``graphs/.usage/<graph_id>``, else ``created_at``."""
    path = runtime / GRAPHS_DIR_NAME / USAGE_DIR_NAME / str(graph_id)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        document = None
    stamp = document.get("last_used") if isinstance(document, dict) else None
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return float(stamp), "usage"
    if created_at is not None:
        return float(created_at), "created_at"
    return None, None


def retention_plan(runtime, references, now, older_than_days, *,
                   build_timeout_seconds, export_tasks=None) -> dict:
    """The retention decision for a runtime's graph storage (A1).

    Pure and read-only: it deletes, writes and locks nothing. ``references`` —
    gathered read-only by :func:`agent_harness.interactive.graph_retention_references`
    — maps each graph id to reference records whose contract
    :func:`_reference_protection` describes. A reference protects only while
    its fact holds (an unfinished job, an archive of an unfinished job, an
    active or recently ended call, a binding newer than the cutoff); nothing
    old protects, so finished history expires. An artifact is decided
    ``delete`` only when nothing protects it and it is older than the
    cutoff; a recent preparation or reuse (``graphs/.usage/<graph_id>``,
    never less than one hour ago) always protects, covering the window where
    ``prepare`` has released its lock before the caller wrote the binding.

    Besides the artifacts, the plan decides the binding files (older than the
    cutoff and not named by any protecting call/job reference, or whose
    artifact is missing and older than the cutoff), build staging under
    ``graphs/.staging`` older than twice the build timeout (a crashed
    preparation; anything younger is live), leftover ``graphs/.trash``
    entries (always), the ``.usage`` stamps and ``graph-<id>.lock`` files of
    artifacts decided ``delete``, and — Task 7b — the durable stage exports
    under ``graphs/.staging/exports``: an export whose task still protects
    it (unfinished, or settled and retryable per ``export_tasks``) is kept,
    a settled task's leftover is swept whatever its age, and an export no
    task names is an orphan swept only when older than the cutoff.
    ``bytes_would_free`` totals what a real prune (stage A2) would free; the
    dry run prints exactly this plan.
    """
    runtime = Path(runtime)
    references = {str(key): [dict(record) for record in (records or [])]
                  for key, records in (references or {}).items()}
    now = float(now)
    older_than_days = None if older_than_days is None else float(older_than_days)
    build_timeout = float(build_timeout_seconds)
    cutoff = None if older_than_days is None else now - older_than_days * 86400.0
    # The prepare/prune race window: never delete a graph used inside this
    # window, even with --older-than 0.
    use_window = 3600.0 if older_than_days is None else max(older_than_days * 86400.0, 3600.0)
    staging_timeout = 2.0 * build_timeout

    # References are evaluated once: protection is a property of the record
    # (job status, call state, binding time), never of the artifact.
    protections = {}
    protecting_namers = {}  # binding path -> protecting call/job records naming it
    for graph_id, records in references.items():
        for index, record in enumerate(records):
            protecting, reason = _reference_protection(
                record, cutoff=cutoff, older_than_days=older_than_days)
            protections[(graph_id, index)] = (protecting, reason)
            if protecting and record.get("kind") in ("call", "job", "stage_binding"):
                binding = record.get("binding")
                if isinstance(binding, str) and binding:
                    protecting_namers.setdefault(os.path.normpath(binding), []).append(
                        record.get("where") or binding)

    artifacts = []
    root = runtime / GRAPHS_DIR_NAME
    if root.is_dir():
        for repository in sorted(root.iterdir()):
            if not repository.is_dir() or repository.name.startswith("."):
                continue
            for manifest_path in sorted(repository.rglob("manifest.json")):
                artifacts.append(_artifact_facts(manifest_path, repository))
    artifacts.sort(key=lambda entry: (entry["created_at"] is not None,
                                      entry["created_at"] or 0.0, entry["graph_id"] or ""))

    deleted_graph_ids = []
    for entry in artifacts:
        records = references.get(entry["graph_id"], [])
        shown, reasons = [], []
        for index, record in enumerate(records):
            protecting, reason = protections[(entry["graph_id"], index)]
            shown.append({**record, "protecting": protecting, "reason": reason})
            if protecting:
                reasons.append(reason)
        last_used, last_used_from = _read_last_used(runtime, entry["graph_id"],
                                                   entry["created_at"])
        entry["last_used"] = last_used
        entry["last_used_from"] = last_used_from
        if last_used is not None and now - last_used < use_window:
            reasons.append(f"recent use: last used less than {_duration_words(use_window)} ago")
        if cutoff is None:
            age_reason = "no age threshold was given: nothing is old enough to delete"
        elif entry["created_at"] is None:
            age_reason = "the creation time is unknown: not provably older than the cutoff"
        elif entry["created_at"] < cutoff:
            age_reason = None
        else:
            age_reason = (f"created less than {_duration_words(older_than_days * 86400.0)} ago "
                          "(younger than the cutoff)")
        entry["references"] = shown
        if reasons:
            entry["decision"] = "keep"
            entry["reasons"] = [*reasons, *([age_reason] if age_reason else [])]
        elif age_reason is None:
            entry["decision"] = "delete"
            entry["reasons"] = ["no protecting reference and older than the cutoff"]
            deleted_graph_ids.append(entry["graph_id"])
        else:
            entry["decision"] = "keep"
            entry["reasons"] = [age_reason]

    bindings = []
    bindings_dir = root / BINDINGS_DIR_NAME
    if bindings_dir.is_dir():
        for path in sorted(bindings_dir.glob("*.json")):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = None
            entry = {"binding": str(path), "graph_id": None, "artifact": None,
                     "artifact_exists": False, "mtime": mtime, "captured_at": None}
            document = None
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            if isinstance(document, dict):
                entry["graph_id"] = document.get("graph_id")
                entry["artifact"] = document.get("artifact")
                entry["captured_at"] = document.get("captured_at")
            artifact = entry["artifact"]
            entry["artifact_exists"] = bool(artifact) and Path(artifact).is_dir()
            stamp = mtime if mtime is not None else entry["captured_at"]
            old = cutoff is not None and stamp is not None and stamp < cutoff
            named = protecting_namers.get(os.path.normpath(str(path)))
            if not entry["artifact_exists"]:
                why = ("unreadable binding" if document is None
                       else "binding names no artifact" if not artifact
                       else "artifact directory is missing")
                if old:
                    entry["decision"], entry["reasons"] = "delete", [f"{why} and older than the cutoff"]
                else:
                    entry["decision"], entry["reasons"] = "keep", [
                        f"{why}, but not provably older than the cutoff"]
            elif cutoff is not None and stamp is not None and stamp > cutoff:
                entry["decision"], entry["reasons"] = "keep", ["binding is newer than the cutoff"]
            elif named:
                entry["decision"], entry["reasons"] = "keep", [
                    "named by a protecting call/job/stage-binding reference: " + ", ".join(named)]
            elif old:
                entry["decision"], entry["reasons"] = "delete", [
                    "older than the cutoff and not named by any protecting call/job reference"]
            else:
                entry["decision"], entry["reasons"] = "keep", [
                    "binding time or cutoff is unknown: not provably old"]
            bindings.append(entry)

    staging = []
    staging_dir = root / STAGING_DIR_NAME
    if staging_dir.is_dir():
        for path in sorted(staging_dir.iterdir()):
            if path.name == EXPORTS_DIR_NAME:
                # Durable stage exports (Task 7a) outlive any build: they are
                # the queue's accepted-snapshot inputs, never crashed
                # preparation leftovers.
                staging.append({"path": str(path), "age_seconds": 0.0,
                                "decision": "keep",
                                "reason": "durable stage exports: never stale staging"})
                # Task 7b decides each export on its task's facts.
                for export in sorted(path.iterdir()):
                    if not export.is_dir() or export.is_symlink():
                        continue
                    try:
                        age = now - export.stat().st_mtime
                    except OSError:
                        continue
                    fact = (export_tasks or {}).get(export.name)
                    entry = {"path": str(export), "age_seconds": round(age, 3)}
                    if fact is None:
                        old = cutoff is not None and age > (older_than_days * 86400.0
                                                            if older_than_days is not None
                                                            else 0.0)
                        if old:
                            entry["decision"] = "delete"
                            entry["reason"] = ("orphaned stage export: no task names it and "
                                               "it is older than the cutoff")
                        else:
                            entry["decision"] = "keep"
                            entry["reason"] = ("orphaned stage export, but not provably older "
                                               "than the cutoff")
                    elif fact.get("protected"):
                        entry["decision"] = "keep"
                        entry["reason"] = (f"its task {export.name} is {fact.get('state')} "
                                           "(unfinished, or settled and can still be retried)")
                    else:
                        entry["decision"] = "delete"
                        entry["reason"] = (f"its task {export.name} settled "
                                           f"({fact.get('state')}) and can no longer be retried")
                    staging.append(entry)
                continue
            try:
                age = now - path.stat().st_mtime
            except OSError:
                continue
            entry = {"path": str(path), "age_seconds": round(age, 3)}
            if age > staging_timeout:
                entry["decision"] = "delete"
                entry["reason"] = ("stale preparation staging: older than twice the build "
                                   f"timeout ({_duration_words(staging_timeout)})")
            else:
                entry["decision"] = "keep"
                entry["reason"] = ("live preparation: younger than twice the build "
                                   f"timeout ({_duration_words(staging_timeout)})")
            staging.append(entry)

    trash = []
    trash_dir = root / TRASH_DIR_NAME
    if trash_dir.is_dir():
        for path in sorted(trash_dir.iterdir()):
            trash.append({"path": str(path), "decision": "delete",
                          "reason": "leftover trash from an interrupted prune"})

    usage_files, lock_files = [], []
    usage_dir, locks_dir = root / USAGE_DIR_NAME, root / ARTIFACT_LOCKS_DIR_NAME
    for graph_id in sorted(set(deleted_graph_ids)):
        usage_path = usage_dir / graph_id
        if usage_path.is_file():
            usage_files.append({"path": str(usage_path), "graph_id": graph_id,
                                "decision": "delete",
                                "reason": "usage stamp of a deleted artifact"})
        lock_path = locks_dir / f"graph-{graph_id}.lock"
        if lock_path.is_file():
            lock_files.append({"path": str(lock_path), "graph_id": graph_id,
                               "decision": "delete",
                               "reason": "build lock of a deleted artifact"})

    def _size(path):
        path = Path(path)
        try:
            return _directory_size(path) if path.is_dir() else path.stat().st_size
        except OSError:
            return 0

    counts = {
        "artifacts": len(artifacts),
        "artifacts_keep": sum(1 for entry in artifacts if entry["decision"] == "keep"),
        "artifacts_delete": sum(1 for entry in artifacts if entry["decision"] == "delete"),
        "bindings": len(bindings),
        "bindings_delete": sum(1 for entry in bindings if entry["decision"] == "delete"),
        "staging": len(staging),
        "staging_delete": sum(1 for entry in staging if entry["decision"] == "delete"),
        "trash": len(trash),
        "usage_files": len(usage_files),
        "lock_files": len(lock_files),
    }
    bytes_would_free = (
        sum(entry["size_bytes"] for entry in artifacts if entry["decision"] == "delete")
        + sum(_size(entry["binding"]) for entry in bindings if entry["decision"] == "delete")
        + sum(_size(entry["path"]) for entry in staging if entry["decision"] == "delete")
        + sum(_size(entry["path"]) for entry in trash)
        + sum(_size(entry["path"]) for entry in usage_files)
        + sum(_size(entry["path"]) for entry in lock_files))
    return {"schema": RETENTION_SCHEMA, "runtime": str(runtime), "now": now,
            "older_than_days": older_than_days, "cutoff": cutoff,
            "use_window_seconds": use_window,
            "staging_timeout_seconds": staging_timeout,
            "dry_run": True, "deletes_nothing": True,
            "artifacts": artifacts, "bindings": bindings, "staging": staging,
            "trash": trash, "usage_files": usage_files, "lock_files": lock_files,
            "counts": counts, "bytes_would_free": bytes_would_free}


# --------------------------------------------------------------------------
# Real prune (stage A2)
# --------------------------------------------------------------------------


def _binding_references(runtime: Path, graph_id: str) -> list[dict]:
    """Fresh binding-file references for one graph id (the A2 re-check).

    Re-reads ``<runtime>/graphs/bindings`` after the per-artifact lock is
    held: a binding written between the retention plan and the deletion must
    still protect its graph. The records follow the collector's ``binding``
    contract (:func:`_reference_protection`): ``path``, ``mtime`` and the
    document's ``captured_at``.
    """
    directory = Path(runtime) / GRAPHS_DIR_NAME / BINDINGS_DIR_NAME
    records = []
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(document, dict) or document.get("graph_id") != graph_id:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        records.append({"kind": "binding", "where": str(path), "path": str(path),
                        "mtime": mtime, "captured_at": document.get("captured_at")})
    return records


def _remove_file(path) -> None:
    """Unlink one file (A2 seam: per-item errors are reported, never fatal)."""
    os.unlink(path)


def _remove_tree(path) -> None:
    """Remove one directory tree (A2 seam: per-item errors are reported)."""
    shutil.rmtree(path)


# --------------------------------------------------------------------------
# Controller storage
# --------------------------------------------------------------------------


def staging_area(runtime) -> Path:
    """The graph staging area ``<runtime>/graphs/.staging`` — the one path
    source for everything that stages graphs or excuses helper-build writes
    inside the runtime (Task 7a's ``maintenance_storage``)."""
    return Path(runtime) / GRAPHS_DIR_NAME / STAGING_DIR_NAME


def stage_export_dir(runtime, name) -> Path:
    """The durable export directory of one maintenance stage refresh
    (Task 7a): ``<staging>/exports/<name>``. Lives inside the runtime's
    graph staging area — the only place an export record's export_path may
    point — but outside the stale-staging sweep, so a queued refresh
    outlives crashed-preparation cleanup."""
    return staging_area(runtime) / EXPORTS_DIR_NAME / name


def stage_bindings_dir(runtime) -> Path:
    """``<runtime>/graphs/stage-bindings`` — the published per-stage binding
    records (Task 7b): one JSON file per accepted-stage refresh task, named
    by task id and rewritten when that task refreshes again."""
    return Path(runtime) / GRAPHS_DIR_NAME / STAGE_BINDINGS_DIR_NAME


#: The keys every stage binding record carries (Task 7b's contract).
STAGE_BINDING_KEYS = ("schema", "task_id", "stage_id", "repository", "worktree",
                      "scope", "snapshot", "tree", "graph_id", "artifact",
                      "binding", "created_at")


def write_stage_binding(runtime, record: dict) -> Path:
    """Atomically publish (or rewrite) one task's stage binding record.

    Controller-side input only: the record is the queue's own summary of a
    ``ready`` ``prepare_export`` result (validated here by shape), never
    worker or query input. Returns the written path."""
    if not isinstance(record, dict) or set(record) != set(STAGE_BINDING_KEYS) \
            or record.get("schema") != STAGE_BINDING_SCHEMA:
        raise ValueError("a stage binding record carries exactly the stage-binding keys")
    directory = stage_bindings_dir(runtime)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{record['task_id']}.json"
    payload = json.dumps(record, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    temporary = directory / (f".{record['task_id']}.json.tmp-"
                              f"{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def read_stage_bindings(runtime) -> list[dict]:
    """Every published stage binding record, oldest first
    (``created_at``, then task id). Unreadable files are skipped — a stage
    binding is context, never authority, so a damaged record must not stop
    the readers that distribute or protect graphs."""
    directory = stage_bindings_dir(runtime)
    records = []
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(document, dict) and document.get("schema") == STAGE_BINDING_SCHEMA \
                and document.get("graph_id"):
            document = {**document, "path": str(path)}
            records.append(document)
    records.sort(key=lambda record: (record.get("created_at") or 0,
                                     str(record.get("task_id") or "")))
    return records


class GraphStore:
    """Controller-owned graph storage under a harness runtime directory.

    Published artifacts live under ``<runtime>/graphs/<repo>/<scope>/<graph>``
    and are immutable once published; exports and builds happen in separate
    staging directories (``<runtime>/graphs/.staging``), never inside the
    user's repository. Builds run under a per-key ``flock`` so concurrent
    preparations of the same artifact deduplicate, and publication is a single
    atomic rename that can never replace an existing artifact.
    """

    def __init__(self, runtime_dir, settings=None, *, builder=None, toolchain=None,
                 excluded_dirs=None, excluded_files=None, max_file_bytes=None,
                 locks_dir=None, staging_dir=None, command_wrapper=None):
        self.runtime = Path(runtime_dir).resolve()
        self.settings = settings if settings is not None else GraphifySettings(enabled=False)
        self.root = self.runtime / GRAPHS_DIR_NAME
        self.staging = Path(staging_dir).resolve() if staging_dir else self.root / STAGING_DIR_NAME
        self.locks_dir = Path(locks_dir).resolve() if locks_dir else self.runtime / REPO_LOCKS_DIR_NAME
        self.artifact_locks_dir = self.root / ARTIFACT_LOCKS_DIR_NAME
        self.excluded_dirs = frozenset(excluded_dirs) if excluded_dirs is not None else DEFAULT_EXCLUDED_DIRS
        self.excluded_files = frozenset(excluded_files) if excluded_files is not None else DEFAULT_EXCLUDED_FILES
        self.max_file_bytes = max_file_bytes if max_file_bytes is not None else DEFAULT_MAX_FILE_BYTES
        self._injected_builder = builder
        self._injected_toolchain = toolchain
        self._command_wrapper = command_wrapper
        self._toolchain_cache = None
        self._adapter = None

    # -- configuration ----------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self.settings and self.settings.enabled)

    def artifact_dir(self, repository_id: str, scope: str, graph_id: str) -> Path:
        return self.root / repository_id / scope_directory_name(scope) / graph_id

    def published_artifacts(self) -> list[Path]:
        """Every published artifact directory (staging and locks excluded)."""
        found = []
        if not self.root.is_dir():
            return found
        for repository in sorted(self.root.iterdir()):
            if not repository.is_dir() or repository.name.startswith("."):
                continue
            found.extend(sorted(repository.rglob("manifest.json")))
        return [path.parent for path in found]

    # -- toolchain and builder --------------------------------------------

    def adapter(self) -> GraphifyAdapter:
        if self._adapter is None:
            # The tested-version allowlist is implementation state, not
            # profile configuration (AM-004).
            self._adapter = GraphifyAdapter(
                python=self.settings.python,
                supported_versions=SUPPORTED_GRAPHIFY_VERSIONS,
                build_timeout=self.settings.build_timeout_seconds,
                query_timeout=self.settings.query_timeout_seconds,
            )
        return self._adapter

    def _toolchain(self) -> dict:
        if self._toolchain_cache is not None:
            return self._toolchain_cache
        if self._injected_toolchain is not None:
            payload = dict(self._injected_toolchain)
            missing = [key for key in ("version", "python", "code_extensions",
                                       "package_digest", "dependencies") if key not in payload]
            if missing:
                raise GraphifyError(f"injected toolchain identity is missing keys: {missing}")
        else:
            payload = self.adapter().toolchain()
        if payload["version"] not in SUPPORTED_GRAPHIFY_VERSIONS:
            raise GraphifyUnsupported(
                f"graphifyy {payload['version']} is not a tested adapter version "
                f"(supported: {', '.join(SUPPORTED_GRAPHIFY_VERSIONS)})"
            )
        self._toolchain_cache = payload
        return payload

    def _builder(self):
        if self._injected_builder is not None:
            return self._injected_builder
        adapter = self.adapter()
        wrapper = self._command_wrapper

        def build(source: Path, out_dir: Path) -> dict:
            if wrapper is not None:
                # The controller-configured sandbox wrapper (Task 7a): the
                # real Graphify extraction runs under the helper profile.
                return adapter.extract(source, out_dir, command_wrapper=wrapper)
            return adapter.extract(source, out_dir)

        return build

    # -- locking ----------------------------------------------------------

    @contextmanager
    def _artifact_lock(self, graph_id: str):
        """Serialize build+publish per graph key (concurrent preps dedupe)."""
        self.artifact_locks_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.artifact_locks_dir / f"graph-{graph_id}.lock",
                     os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _record_usage(self, graph_id: str, repository_id: str, scope_relative: str) -> None:
        """Write the per-artifact last-use stamp, under the artifact lock (A1).

        ``<runtime>/graphs/.usage/<graph_id>`` records when this graph was
        last prepared or reused, so a prune can honour the recent-use rule
        after ``prepare`` has already released its lock — the prepare/prune
        race window where a reused graph must not disappear under a caller
        that is about to write its binding. Best effort by contract: a failed
        stamp must never fail the preparation, so every ``OSError`` is
        swallowed silently.
        """
        try:
            directory = self.root / USAGE_DIR_NAME
            directory.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"graph_id": graph_id, "last_used": time.time(),
                                  "repository": repository_id, "scope": scope_relative},
                                 sort_keys=True) + "\n"
            temporary = directory / f".{graph_id}.tmp-{os.getpid()}"
            try:
                temporary.write_text(payload, encoding="utf-8")
                os.replace(temporary, directory / graph_id)
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            pass

    # -- prune (A2) -------------------------------------------------------

    @contextmanager
    def _prune_lock(self):
        """The prune-wide flock at ``graphs/.locks/prune.lock`` (A2).

        Non-blocking: one prune at a time, so two prunes can never race each
        other's rename and re-check. Yields ``False`` when another prune
        holds it — the caller reports ``busy`` and deletes nothing.
        """
        self.artifact_locks_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.artifact_locks_dir / "prune.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextmanager
    def _artifact_lock_nb(self, graph_id: str):
        """Non-blocking probe of a graph's build lock (A2).

        Yields ``True`` when the caller holds the lock — or when no lock file
        exists at all, in which case nothing can be preparing this graph —
        and ``False`` when another holder has it. Never creates the lock
        file: this is a crash-recovery probe, not a preparation.
        """
        path = self.artifact_locks_dir / f"graph-{graph_id}.lock"
        try:
            fd = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            yield True
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _remove_lock_file_if_free(self, path: Path):
        """Unlink a lock file nobody holds; ``None`` while it is held (A2)."""
        size = path.stat().st_size
        fd = os.open(path, os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return None
            try:
                os.unlink(path)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
            return size
        finally:
            os.close(fd)

    def _prunable_path(self, path):
        """Whether prune may delete ``path``: a real path inside ``graphs/``.

        Symlinks are never followed — a planted link is skipped with a
        reason, never deleted through — and every component below
        ``<runtime>/graphs`` must be a real directory, so no rename or
        removal can reach anything outside the graph storage.
        """
        path = Path(os.path.abspath(str(path)))
        if path.is_symlink():
            return False, "refusing to follow a symlink"
        if self.root not in path.parents:
            return False, f"path is not inside {self.root}"
        current = self.root
        for part in path.relative_to(self.root).parts:
            current = current / part
            if current.is_symlink():
                return False, "refusing to follow a symlink"
        return True, None

    def _artifact_recheck(self, graph_id, created_at, references, now, older_than_days):
        """Whether one planned deletion is still safe, under the lock (A2).

        Re-reads the graph's ``.usage`` stamp and re-collects its binding
        files — the two facts that can change between the retention plan and
        the deletion — and re-evaluates every reference record the caller
        collected. Returns ``(deletable, reasons)``; the reasons explain a
        refusal (a fresh preparation or reuse, a new binding, a protecting
        job/call/archive, or an age that is no longer provable).
        """
        older_than = None if older_than_days is None else float(older_than_days)
        cutoff = None if older_than is None else now - older_than * 86400.0
        use_window = 3600.0 if older_than is None else max(older_than * 86400.0, 3600.0)
        reasons = []
        records = [record for record in (references or {}).get(graph_id) or []
                   if record.get("kind") != "binding"]
        records.extend(_binding_references(self.runtime, graph_id))
        for record in records:
            protecting, reason = _reference_protection(
                record, cutoff=cutoff, older_than_days=older_than)
            if protecting:
                reasons.append(reason)
        last_used, _ = _read_last_used(self.runtime, graph_id, created_at)
        if last_used is not None and now - last_used < use_window:
            reasons.append(f"recent use: last used less than {_duration_words(use_window)} ago")
        if cutoff is None:
            reasons.append("no age threshold was given: nothing is old enough to delete")
        elif created_at is None:
            reasons.append("the creation time is unknown: not provably older than the cutoff")
        elif created_at >= cutoff:
            reasons.append(f"created less than {_duration_words(older_than * 86400.0)} ago "
                           "(younger than the cutoff)")
        return not reasons, reasons

    def prune(self, references, now, older_than_days, *, dry_run=False,
              export_tasks=None) -> dict:
        """Preview or execute the retention plan for this runtime's graphs.

        Driven only by :func:`retention_plan` (A1), so ``dry_run=True``
        returns exactly the plan a real run executes — the same decision
        function, the same lists. ``export_tasks`` (Task 7b) carries the
        stage-export facts the caller collected (task state and whether it
        still protects its export); without it every stage export is an
        orphan to the sweep. A real run first takes the prune-wide
        flock (``graphs/.locks/prune.lock``): a second concurrent prune
        returns ``status "busy"`` and deletes nothing. Every planned
        artifact deletion then takes the graph's own build lock (the lock
        ``prepare`` uses), re-checks the graph's usage stamp and binding
        files, renames the artifact into ``graphs/.trash/<id>-<uuid>``,
        re-checks once more and renames it back if a new protecting
        reference appeared, and only then removes the trash entry and the
        usage stamp. Binding files, stale staging, leftover trash (crash
        recovery), lock files of deleted graphs (never while held) and
        empty scope/repository directories follow; an :class:`OSError` on
        one item is reported and the rest continue. Nothing outside
        ``<runtime>/graphs/`` is touched, and symlinks are never followed.
        """
        if dry_run:
            plan = retention_plan(self.runtime, references, now, older_than_days,
                                  build_timeout_seconds=self.settings.build_timeout_seconds,
                                  export_tasks=export_tasks)
            return {**plan, "status": "dry_run"}
        with self._prune_lock() as acquired:
            if not acquired:
                return {
                    "schema": RETENTION_SCHEMA, "status": "busy",
                    "runtime": str(self.runtime), "now": float(now),
                    "older_than_days": older_than_days,
                    "dry_run": False, "deletes_nothing": True,
                    "reason": "another prune is already running; nothing was deleted",
                    "bytes_freed": 0, "errors": [],
                }
            plan = retention_plan(self.runtime, references, now, older_than_days,
                                  build_timeout_seconds=self.settings.build_timeout_seconds,
                                  export_tasks=export_tasks)
            return self._execute_plan(plan, references, now, older_than_days)

    def _execute_plan(self, plan, references, now, older_than_days) -> dict:
        """Carry out one retention plan; per-item failures never stop the run."""
        errors: list[str] = []
        freed = 0

        def record_error(result, what, exc):
            result["outcome"] = "error"
            result["error"] = f"{what}: {exc}"
            errors.append(f"{what}: {exc}")

        # -- artifacts: lock, re-check, rename to trash, re-check, remove --
        artifacts = []
        deleted_graph_ids = set()
        for entry in plan["artifacts"]:
            result = {**entry, "bytes_freed": 0}
            artifacts.append(result)
            if entry["decision"] != "delete":
                result["outcome"] = "kept"
                continue
            graph_id, artifact_dir = entry["graph_id"], Path(entry["path"])
            try:
                with self._artifact_lock(graph_id):
                    if not artifact_dir.exists() and not artifact_dir.is_symlink():
                        # Already gone (an interrupted earlier run, or a hand
                        # removal): the deletion stands, freeing nothing more.
                        result["outcome"] = "deleted"
                        deleted_graph_ids.add(graph_id)
                        continue
                    allowed, reason = self._prunable_path(artifact_dir)
                    if not allowed:
                        result["outcome"] = "skipped"
                        result["outcome_reason"] = reason
                        continue
                    deletable, reasons = self._artifact_recheck(
                        graph_id, entry.get("created_at"), references, now, older_than_days)
                    if not deletable:
                        result["outcome"] = "kept"
                        result["reasons"] = reasons
                        result["outcome_reason"] = "; ".join(reasons)
                        continue
                    trash = self.root / TRASH_DIR_NAME / f"{graph_id}-{uuid.uuid4().hex}"
                    trash.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.rename(artifact_dir, trash)
                    except OSError as exc:
                        record_error(result, f"artifact {graph_id}: could not move "
                                             f"{artifact_dir} to {trash}", exc)
                        continue
                    try:
                        # Re-check once more after the rename: a binding that
                        # appeared meanwhile restores the artifact in place.
                        still, late = self._artifact_recheck(
                            graph_id, entry.get("created_at"), references, now, older_than_days)
                        if not still:
                            os.rename(trash, artifact_dir)
                            result["outcome"] = "kept"
                            result["reasons"] = late
                            result["outcome_reason"] = "; ".join(late)
                            continue
                        size = _directory_size(trash)
                        _remove_tree(trash)
                    except OSError as exc:
                        # The artifact is already renamed out of the published
                        # tree, so the graph counts as deleted (or was meant
                        # to be restored); the leftover trash entry is removed
                        # by the next prune.
                        deleted_graph_ids.add(graph_id)
                        record_error(result, f"artifact {graph_id}: moved to {trash} "
                                             "but the deletion could not be finished", exc)
                        continue
                    result["outcome"] = "deleted"
                    result["bytes_freed"] = size
                    freed += size
                    deleted_graph_ids.add(graph_id)
            except OSError as exc:
                record_error(result, f"artifact {graph_id}", exc)

        # -- binding files ---------------------------------------------------
        bindings = []
        cutoff = plan["cutoff"]
        for entry in plan["bindings"]:
            result = {**entry, "bytes_freed": 0}
            bindings.append(result)
            if entry["decision"] != "delete":
                result["outcome"] = "kept"
                continue
            path = Path(entry["binding"])
            try:
                if not path.exists() and not path.is_symlink():
                    result["outcome"] = "deleted"
                    continue
                allowed, reason = self._prunable_path(path)
                if not allowed:
                    result["outcome"] = "skipped"
                    result["outcome_reason"] = reason
                    continue
                if cutoff is not None:
                    try:
                        mtime = path.stat().st_mtime
                    except OSError:
                        mtime = None
                    if mtime is not None and mtime > cutoff:
                        result["outcome"] = "kept"
                        result["outcome_reason"] = ("rewritten since the plan: "
                                                    "newer than the cutoff")
                        continue
                size = path.stat().st_size
                _remove_file(path)
                result["outcome"] = "deleted"
                result["bytes_freed"] = size
                freed += size
            except OSError as exc:
                record_error(result, f"binding {path}", exc)

        # -- build staging and leftover trash --------------------------------
        staging, trash_entries = [], []
        for entries, key in ((staging, "staging"), (trash_entries, "trash")):
            for entry in plan[key]:
                result = {**entry, "bytes_freed": 0}
                entries.append(result)
                if entry["decision"] != "delete":
                    result["outcome"] = "kept"
                    continue
                path = Path(entry["path"])
                try:
                    if not path.exists() and not path.is_symlink():
                        result["outcome"] = "deleted"
                        continue
                    allowed, reason = self._prunable_path(path)
                    if not allowed:
                        result["outcome"] = "skipped"
                        result["outcome_reason"] = reason
                        continue
                    size = _directory_size(path) if path.is_dir() else path.stat().st_size
                    if path.is_dir():
                        if any(parent.name == EXPORTS_DIR_NAME for parent in path.parents):
                            # A stage export is frozen (0o555/0o444): unfreeze
                            # bottom-up before the removal (Task 7b).
                            remove_frozen_tree(path)
                        else:
                            _remove_tree(path)
                    else:
                        _remove_file(path)
                    result["outcome"] = "deleted"
                    result["bytes_freed"] = size
                    freed += size
                except OSError as exc:
                    record_error(result, f"{key.rstrip('s')} {path}", exc)

        # -- usage stamps of deleted graphs -----------------------------------
        usage_entries = []
        for entry in plan["usage_files"]:
            result = {**entry, "bytes_freed": 0}
            usage_entries.append(result)
            path = Path(entry["path"])
            if entry["graph_id"] not in deleted_graph_ids:
                result["outcome"] = "kept"
                result["outcome_reason"] = "its artifact was kept"
                continue
            try:
                if not path.exists() and not path.is_symlink():
                    result["outcome"] = "deleted"
                    continue
                allowed, reason = self._prunable_path(path)
                if not allowed:
                    result["outcome"] = "skipped"
                    result["outcome_reason"] = reason
                    continue
                size = path.stat().st_size
                _remove_file(path)
                result["outcome"] = "deleted"
                result["bytes_freed"] = size
                freed += size
            except OSError as exc:
                record_error(result, f"usage stamp {path}", exc)

        # -- lock files of deleted graphs (never while held) ------------------
        lock_entries = []
        planned_locks = {entry["graph_id"]: entry for entry in plan["lock_files"]}
        for entry in plan["lock_files"]:
            result = {**entry, "bytes_freed": 0}
            lock_entries.append(result)
            if entry["graph_id"] not in deleted_graph_ids:
                result["outcome"] = "kept"
                result["outcome_reason"] = "its artifact was kept"
                continue
            path = Path(entry["path"])
            try:
                if not path.exists() and not path.is_symlink():
                    result["outcome"] = "deleted"
                    continue
                allowed, reason = self._prunable_path(path)
                if not allowed:
                    result["outcome"] = "skipped"
                    result["outcome_reason"] = reason
                    continue
                size = self._remove_lock_file_if_free(path)
                if size is None:
                    result["outcome"] = "kept"
                    result["outcome_reason"] = ("the lock is currently held; "
                                                "it is left in place")
                else:
                    result["outcome"] = "deleted"
                    result["bytes_freed"] = size
                    freed += size
            except OSError as exc:
                record_error(result, f"lock file {path}", exc)
        # Taking a deleted graph's build lock may have created a lock file the
        # plan never saw (the artifact had none). Removing it again restores
        # the pre-run state; it gets no report entry, so the executed list
        # stays exactly the plan's.
        for graph_id in sorted(deleted_graph_ids - set(planned_locks)):
            path = self.artifact_locks_dir / f"graph-{graph_id}.lock"
            try:
                if path.exists() and not path.is_symlink():
                    self._remove_lock_file_if_free(path)
            except OSError:
                pass

        # -- crash recovery: stamps and locks of vanished graphs ---------------
        accounted = {entry["graph_id"] for entry in plan["artifacts"]}
        freed += self._cleanup_vanished_graphs(accounted, usage_entries,
                                               lock_entries, errors)

        # -- empty scope/repository directories --------------------------------
        removed_directories = self._remove_empty_directories()

        def done(entries):
            return sum(1 for entry in entries if entry.get("outcome") == "deleted")

        counts = {**plan["counts"],
                  "artifacts_deleted": done(artifacts),
                  "bindings_deleted": done(bindings),
                  "staging_deleted": done(staging),
                  "trash_deleted": done(trash_entries),
                  "usage_files_deleted": done(usage_entries),
                  "lock_files_deleted": done(lock_entries),
                  "directories_removed": len(removed_directories),
                  "errors": len(errors)}
        return {**plan,
                "status": "pruned", "dry_run": False, "deletes_nothing": False,
                "artifacts": artifacts, "bindings": bindings, "staging": staging,
                "trash": trash_entries, "usage_files": usage_entries,
                "lock_files": lock_entries,
                "removed_directories": [str(path) for path in removed_directories],
                "deleted": {
                    "artifacts": [entry["path"] for entry in artifacts
                                  if entry.get("outcome") == "deleted"],
                    "bindings": [entry["binding"] for entry in bindings
                                 if entry.get("outcome") == "deleted"],
                    "staging": [entry["path"] for entry in staging
                                if entry.get("outcome") == "deleted"],
                    "trash": [entry["path"] for entry in trash_entries
                              if entry.get("outcome") == "deleted"],
                    "usage_files": [entry["path"] for entry in usage_entries
                                    if entry.get("outcome") == "deleted"],
                    "lock_files": [entry["path"] for entry in lock_entries
                                   if entry.get("outcome") == "deleted"],
                },
                "counts": counts, "bytes_freed": freed, "errors": errors}

    def _cleanup_vanished_graphs(self, accounted_graph_ids, usage_entries, lock_entries,
                                 errors) -> int:
        """Remove usage stamps and lock files of graphs with no artifact left.

        An interrupted prune can die between the rename into ``.trash`` and
        this stamp/lock cleanup, leaving a graph with neither a published
        artifact nor a plan entry (the next plan no longer sees it). Under
        each such graph's own non-blocking artifact lock — a held lock means
        something is rebuilding or deleting it, so it is left alone — and
        only when no published artifact exists, its stamp and lock file are
        removed. Graphs the plan accounted for are skipped: their stamps and
        locks were handled (or reported) by the main steps. Returns the bytes
        freed.
        """
        freed = 0
        usage_dir = self.root / USAGE_DIR_NAME
        vanished = set()
        if usage_dir.is_dir():
            for path in sorted(usage_dir.iterdir()):
                if path.name.startswith(".") or path.is_symlink() or not path.is_file():
                    continue
                if path.name not in accounted_graph_ids:
                    vanished.add(path.name)
        handled_locks = {Path(entry["path"]).name for entry in lock_entries}
        if self.artifact_locks_dir.is_dir():
            for path in sorted(self.artifact_locks_dir.glob("graph-*.lock")):
                if path.is_symlink():
                    continue
                graph_id = path.name[len("graph-"):-len(".lock")]
                if graph_id not in accounted_graph_ids and path.name not in handled_locks:
                    vanished.add(graph_id)
        for graph_id in sorted(vanished):
            usage_path = usage_dir / graph_id
            lock_path = self.artifact_locks_dir / f"graph-{graph_id}.lock"
            usage_entry = None
            if usage_path.exists():
                usage_entry = {"path": str(usage_path), "graph_id": graph_id,
                               "decision": "delete", "bytes_freed": 0,
                               "reason": "usage stamp of a vanished graph (crash recovery)"}
                usage_entries.append(usage_entry)
            lock_entry = None
            if lock_path.exists():
                lock_entry = {"path": str(lock_path), "graph_id": graph_id,
                              "decision": "delete", "bytes_freed": 0,
                              "reason": "build lock of a vanished graph (crash recovery)"}
                lock_entries.append(lock_entry)
            if usage_entry is None and lock_entry is None:
                continue
            try:
                with self._artifact_lock_nb(graph_id) as acquired:
                    if not acquired:
                        for entry in (usage_entry, lock_entry):
                            if entry is not None:
                                entry["outcome"] = "kept"
                                entry["outcome_reason"] = ("the artifact lock is held; "
                                                           "left for the next prune")
                        continue
                    if any(artifact.name == graph_id
                           for artifact in self.published_artifacts()):
                        for entry in (usage_entry, lock_entry):
                            if entry is not None:
                                entry["outcome"] = "kept"
                                entry["outcome_reason"] = "the artifact was rebuilt"
                        continue
                    if usage_entry is not None and not usage_path.is_symlink():
                        allowed, reason = self._prunable_path(usage_path)
                        if allowed:
                            size = usage_path.stat().st_size
                            _remove_file(usage_path)
                            usage_entry.update(outcome="deleted", bytes_freed=size)
                            freed += size
                        else:
                            usage_entry.update(outcome="skipped", outcome_reason=reason)
                    elif usage_entry is not None:
                        usage_entry.update(outcome="skipped",
                                           outcome_reason="refusing to follow a symlink")
                # The lock file goes only while nobody holds it (the artifact
                # lock above is released again): a preparation waiting on it
                # keeps its lock file.
                if lock_entry is not None and "outcome" not in lock_entry:
                    size = self._remove_lock_file_if_free(lock_path)
                    if size is None:
                        lock_entry.update(outcome="kept",
                                          outcome_reason=("the lock is currently held; "
                                                          "it is left in place"))
                    else:
                        lock_entry.update(outcome="deleted", bytes_freed=size)
                        freed += size
            except OSError as exc:
                for entry in (usage_entry, lock_entry):
                    if entry is not None and "outcome" not in entry:
                        entry["outcome"] = "error"
                        entry["error"] = str(exc)
                        errors.append(f"vanished graph {graph_id}: {exc}")
        return freed

    def _remove_empty_directories(self) -> list[Path]:
        """Remove empty scope/repository directories left under graphs/ (A2)."""
        removed = []
        if not self.root.is_dir():
            return removed
        for repository in sorted(self.root.iterdir()):
            if not repository.is_dir() or repository.is_symlink():
                continue
            if repository.name.startswith(".") or repository.name == BINDINGS_DIR_NAME:
                continue
            directories = [path for path in repository.rglob("*")
                           if path.is_dir() and not path.is_symlink()]
            directories.sort(key=lambda path: len(path.parts), reverse=True)
            for directory in directories:
                try:
                    directory.rmdir()  # only an empty directory can be removed
                except OSError:
                    continue
                removed.append(directory)
            try:
                repository.rmdir()
            except OSError:
                continue
            removed.append(repository)
        return removed

    # -- preparation ------------------------------------------------------

    def prepare(self, folder, *, holder="graph-prepare", scope=None, snapshot=None,
                locked=False) -> dict:
        """Capture, identify, build (or reuse) and publish the scope's graph.

        Returns a status dict; graph-level problems are statuses, never
        exceptions. ``status`` is one of ``disabled``, ``folder_busy``,
        ``unavailable``, ``unsupported_version``, ``invalid_scope``,
        ``empty_scope``, ``invalid_export``, ``held``, ``ready``,
        ``build_failed``, ``timeout``, ``invalid_artifact``,
        ``invalid_snapshot``. A ``ready``
        result carries the published manifest plus this preparation's own
        exact snapshot/tree binding (``reused`` tells whether an existing
        immutable artifact already covered the identical corpus).

        ``snapshot`` binds an already captured snapshot commit (a worker
        dispatch's exact call base) instead of taking a fresh one: that
        snapshot is only exported (``folder.export_snapshot``), never
        re-captured, and a missing commit yields ``invalid_snapshot``.
        ``locked=True`` says the caller already holds the repository lock, so
        no lock is acquired again; the two together bind an exact call base
        without touching the lock a second time.

        Task 7a: everything after the capture/export belongs to
        :meth:`prepare_export` — the controller hands it the export record
        (with this preparation's repository facts) and gets the identical
        reuse/build/publish behavior the maintenance refresh uses.
        """
        if not self.enabled:
            return {"status": "disabled",
                    "reason": "graphify is not enabled in this profile"}
        folder = folder if isinstance(folder, Folder) else Folder(folder)
        if snapshot is not None and (not isinstance(snapshot, str) or not snapshot.strip()):
            return {"status": "invalid_snapshot",
                    "reason": "snapshot must be a commit id when given"}
        try:
            # Validated here too (before any staging directory exists) so an
            # unusable toolchain leaves exactly the footprint it always did;
            # prepare_export validates the same fact again for its own callers
            # (the cached probe makes the second check free).
            self._toolchain()
        except GraphifyUnavailable as exc:
            return {"status": "unavailable", "reason": str(exc)}
        except GraphifyUnsupported as exc:
            return {"status": "unsupported_version", "reason": str(exc)}
        except GraphifyError as exc:
            return {"status": "unavailable", "reason": str(exc)}

        if scope is None:
            scope_path, scope_relative = folder.path, folder.relative
        else:
            scope_path = (folder.root / scope).resolve()
            if not (scope_path == folder.root or folder.root in scope_path.parents):
                return {"status": "invalid_scope",
                        "reason": f"scope {scope!r} escapes the repository {folder.root}"}
            if not scope_path.is_dir():
                return {"status": "invalid_scope", "reason": f"scope directory not found: {scope_path}"}
            scope_relative = scope_path.relative_to(folder.root).as_posix() or "."

        try:
            repo_lock = None if locked else folder.lock(self.locks_dir, holder)
        except FolderBusy as exc:
            return {"status": "folder_busy", "holder": exc.holder}

        self.staging.mkdir(parents=True, exist_ok=True)
        preparation = self.staging / f"prep-{uuid.uuid4().hex}"
        try:
            try:
                if snapshot is not None:
                    # Bind the caller's exact snapshot: only export it, never
                    # capture a fresh one (worker dispatch, stages 4/5).
                    try:
                        tree = folder.tree(snapshot)
                    except RuntimeError as exc:
                        return {"status": "invalid_snapshot",
                                "reason": f"snapshot commit not found in {folder.root}: {exc}"}
                    captured_at = _commit_timestamp(folder, snapshot)
                else:
                    snapshot = folder.snapshot(None, "trypulacion graph snapshot",
                                               preparation / "scratch")
                    tree = folder.tree(snapshot)
                    captured_at = time.time()
                export = preparation / "export"
                folder.export_snapshot(snapshot, export)
                record = {
                    "repository_id": repository_identity(folder),
                    "scope": scope_relative,
                    "snapshot": snapshot,
                    "tree": tree,
                    "export_path": str(export),
                    "manifest": export_content_manifest(export),
                    "captured_at": captured_at,
                    "repository_root": str(folder.root),
                    "common_dir": str(folder.common_dir),
                    "worktree_root": str(folder.root),
                    "git_dir": str(folder.git_dir),
                    "scope_path": str(scope_path),
                }
            finally:
                if repo_lock is not None:
                    os.close(repo_lock)
            # The export is immutable from here: the repository lock is free
            # again while identity, build and publication proceed.
            return self.prepare_export(record)
        finally:
            shutil.rmtree(preparation, ignore_errors=True)

    def _export_record_problem(self, record) -> str | None:
        """Why ``record`` is not a valid controller-created export record."""
        if not isinstance(record, dict):
            return "the export record must be a dict"
        keys = set(record)
        missing = [key for key in EXPORT_RECORD_REQUIRED_KEYS if key not in keys]
        unknown = sorted(keys - set(EXPORT_RECORD_REQUIRED_KEYS)
                         - set(EXPORT_RECORD_OPTIONAL_KEYS))
        if missing:
            return f"the export record is missing keys: {', '.join(sorted(missing))}"
        if unknown:
            return f"the export record carries unknown keys: {', '.join(unknown)}"
        for key in ("repository_id", "scope", "snapshot", "tree", "export_path"):
            value = record[key]
            if not isinstance(value, str) or not value.strip():
                return f"the export record's {key} must be a non-empty string"
        scope = record["scope"]
        if scope.startswith("/") or scope == ".." \
                or any(part in ("", "..") for part in scope.split("/") if part != "."):
            return f"the export record's scope is not relative to the export: {scope!r}"
        export = Path(record["export_path"])
        if not export.is_absolute():
            return f"the export path must be absolute: {record['export_path']!r}"
        staging = Path(os.path.realpath(self.staging))
        try:
            resolved = Path(os.path.realpath(export))
        except OSError as exc:
            return f"the export directory cannot be resolved: {exc}"
        if not (resolved == staging or staging in resolved.parents):
            return (f"the export must live inside the runtime's graph staging area "
                    f"{staging}: {resolved}")
        if not resolved.is_dir():
            return f"the export directory not found: {resolved}"
        captured_at = record.get("captured_at")
        if captured_at is not None and (isinstance(captured_at, bool)
                                        or not isinstance(captured_at, (int, float))):
            return "the export record's captured_at must be a number or null"
        return None

    def prepare_export(self, export_record) -> dict:
        """Identify, build (or reuse) and publish from a finished export.

        The export-consuming half of :meth:`prepare` (Task 7a): the record is
        controller-created and validated — ``repository_id``, ``scope``,
        ``snapshot``, ``tree``, ``export_path`` inside this store's graph
        staging area and a content manifest (relative path to sha256) of the
        export. The export is verified against that manifest first: a file
        that drifted, an unlisted file or a symlink resolving outside the
        export yields ``invalid_export`` — never a build from tampered
        sources. Toolchain/version validation, scope restriction, the
        per-key artifact lock, the (optionally sandboxed) build, artifact
        validation and atomic publication are exactly `prepare`'s; no
        repository lock is taken or needed, so a refresh runs while a coding
        worker holds the repository.

        The build runs through this store's builder; when the controller
        configured a sandbox command wrapper (the maintenance queue's helper
        profile) the real Graphify extraction executes under it, and a host
        that cannot enforce that profile answers ``held`` naming the missing
        capability — never a fallback to an unsandboxed build.
        """
        if not self.enabled:
            return {"status": "disabled",
                    "reason": "graphify is not enabled in this profile"}
        problem = self._export_record_problem(export_record)
        if problem is not None:
            return {"status": "invalid_export", "reason": problem}
        record = export_record
        export = Path(os.path.realpath(record["export_path"]))
        problem = verify_export_content(export, record["manifest"])
        if problem is not None:
            return {"status": "invalid_export", "reason": problem}
        try:
            toolchain = self._toolchain()
        except GraphifyUnavailable as exc:
            return {"status": "unavailable", "reason": str(exc)}
        except GraphifyUnsupported as exc:
            return {"status": "unsupported_version", "reason": str(exc)}
        except GraphifyError as exc:
            return {"status": "unavailable", "reason": str(exc)}

        scope_relative = record["scope"]
        scope_dir = export / scope_relative
        if not scope_dir.is_dir():
            return {"status": "invalid_scope",
                    "reason": f"scope directory not found in the export: {scope_relative}"}

        inputs = admitted_inputs(
            scope_dir,
            code_extensions=toolchain["code_extensions"],
            excluded_dirs=self.excluded_dirs,
            excluded_files=self.excluded_files,
            max_file_bytes=self.max_file_bytes,
        )
        binding = {
            "repository": {"id": record["repository_id"],
                           "root": record.get("repository_root"),
                           "common_dir": record.get("common_dir")},
            "worktree": {"root": record.get("worktree_root"),
                         "git_dir": record.get("git_dir")},
            "scope": {"relative": scope_relative,
                      "path": record.get("scope_path") or str(scope_dir)},
            "snapshot": record["snapshot"],
            "tree": record["tree"],
            "captured_at": record.get("captured_at")
            if isinstance(record.get("captured_at"), (int, float)) else time.time(),
        }
        if not inputs["files"]:
            return {"status": "empty_scope",
                    "reason": "the indexed scope contains no supported code files",
                    "binding": binding, "coverage": inputs}

        identity = compute_identity(
            repository=record["repository_id"],
            scope=scope_relative,
            inputs=inputs,
            policy=policy_document(self.excluded_dirs, self.excluded_files,
                                   self.max_file_bytes),
            toolchain=toolchain,
            adapter=adapter_identity(),
        )
        graph_id = identity["graph_id"]
        final = self.artifact_dir(record["repository_id"], scope_relative, graph_id)

        self.staging.mkdir(parents=True, exist_ok=True)
        preparation = self.staging / f"prep-{uuid.uuid4().hex}"
        try:
            with self._artifact_lock(graph_id):
                if final.exists():
                    try:
                        manifest = validate_artifact(final, expected_identity=identity["payload"])
                    except InvalidArtifact as exc:
                        return {"status": "invalid_artifact", "graph_id": graph_id,
                                "artifact": str(final), "problems": exc.problems,
                                "binding": binding,
                                "reason": "a published artifact for this key failed validation"}
                    self._record_usage(graph_id, record["repository_id"], scope_relative)
                    return self._ready(manifest, final, binding, identity, inputs,
                                       reused=True)

                build = preparation / "build"
                try:
                    corpus = self._materialize_corpus(preparation, scope_dir, inputs)
                    summary = self._builder()(corpus, build)
                except OSError as exc:
                    return {"status": "build_failed",
                            "reason": f"could not materialize the admitted corpus: {exc}",
                            "graph_id": graph_id, "binding": binding}
                except sandbox.BoundaryError as exc:
                    # The host cannot enforce the helper sandbox: hold for
                    # setup, never fall back to an unsandboxed build.
                    return {"status": "held",
                            "reason": f"the host cannot enforce the helper sandbox: {exc}",
                            "kind": "needs_setup", "binding": binding}
                except GraphifyTimeout as exc:
                    return {"status": "timeout", "reason": str(exc), "graph_id": graph_id,
                            "binding": binding}
                except GraphifyUnavailable as exc:
                    return {"status": "unavailable", "reason": str(exc), "binding": binding}
                except GraphifyUnsupported as exc:
                    return {"status": "unsupported_version", "reason": str(exc),
                            "binding": binding}
                except ExtractionError as exc:
                    return {"status": "build_failed", "reason": str(exc), "graph_id": graph_id,
                            "binding": binding}

                try:
                    manifest = self._materialize(preparation / graph_id, final,
                                                 identity=identity, inputs=inputs,
                                                 binding=binding, toolchain=toolchain,
                                                 summary=summary,
                                                 repository_id=record["repository_id"],
                                                 scope_relative=scope_relative)
                except InvalidArtifact as exc:
                    return {"status": "build_failed",
                            "reason": "the built graph failed artifact validation",
                            "problems": exc.problems, "graph_id": graph_id,
                            "binding": binding}
                self._record_usage(graph_id, record["repository_id"], scope_relative)
            return self._ready(manifest, final, binding, identity, inputs, reused=False)
        finally:
            shutil.rmtree(preparation, ignore_errors=True)

    def _materialize_corpus(self, preparation: Path, scope_dir: Path, inputs: dict) -> Path:
        """Materialize exactly the admitted inputs as the extraction corpus.

        The builder never receives the export itself: it receives a fresh
        directory holding only the admitted files, copied at their
        scope-relative paths. Excluded directories, setup bookkeeping,
        oversized/unsupported files, symlinks and extractor configuration
        files such as ``.gitignore``/``.graphifyignore``/``.graphifyrc``
        therefore never reach the parser, and the graph identity — which
        hashes the admitted file list plus the admission policy — fully
        describes what extraction saw (AM-002/AM-005).

        Audit of the installed Graphify 0.9.92 and 0.9.96 extraction inputs
        (graphify/detect.py, cli.py extract path, rcfile.py; re-verified for
        0.9.96 in docs/GRAPHIFY_COMPATIBILITY.md — the ignore-file discovery
        is unchanged between the two versions):

        * ``_load_graphifyignore`` reads ``.gitignore`` AND ``.graphifyignore``
          from the scan root and from EVERY ancestor directory up to the
          nearest VCS root (``_find_vcs_root`` walks up for a valid ``.git``
          or any ``.hg``/``.svn``/``_darcs``/``.fossil`` marker and ignores
          ``GIT_CEILING_DIRECTORIES``); nested ignore files below the scan
          root are read during the walk. Ancestor patterns were verified to
          exclude corpus files (an ancestor ``.graphifyignore``/``.gitignore``
          containing ``tools/`` silently drops ``tools/cli.py``).
        * When that ceiling has a ``.git``, git's user-global excludes
          (``core.excludesFile``, default ``~/.config/git/ignore``), the
          repo's ``$GIT_DIR/info/exclude`` and ``git ls-files`` tracked keys
          also participate.
        * ``<root>/.graphifyrc`` is read from the scan root only (never
          ancestors); ``GRAPHIFY_*`` environment variables and the output
          directory are already scrubbed/pinned by the adapter.

        Because runtime staging can live inside a Git repository (it does in
        tests), the empty ``CORPUS_CEILING_MARKER`` directory is placed in
        the preparation dir (the corpus's parent) so graphify's ancestor
        walk stops at this fresh controller-owned directory: no ignore
        files exist in it or the corpus, and the marker is not ``.git``, so
        the home-dir/global git excludes are never consulted either. The
        staging parents therefore cannot contribute extraction inputs.
        """
        corpus = preparation / CORPUS_DIR_NAME
        corpus.mkdir(parents=True)
        for relative, _ in inputs["files"]:
            destination = corpus / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(scope_dir / relative, destination)
        (preparation / CORPUS_CEILING_MARKER).mkdir(exist_ok=True)
        return corpus

    def _ready(self, manifest, final, binding, identity, inputs, *, reused) -> dict:
        return {
            "status": "ready",
            "reused": reused,
            "graph_id": identity["graph_id"],
            "artifact": str(final),
            "manifest": manifest,
            "binding": binding,
            "identity": identity["payload"],
            "coverage": inputs["counts"],
            "sources": sorted({_normalize(path) for path, _ in inputs["files"]}),
        }

    def write_binding(self, result: dict, context: str = "working_tree") -> Path:
        """Persist the binding document of a ``ready`` prepare result.

        Saved atomically under ``<runtime>/graphs/bindings/<binding-id>.json``;
        the id derives from graph + snapshot + scope + context, so preparing
        an identical state again rewrites the same file with identical
        content. Returns the path of the saved binding.
        """
        document = build_binding(result, self.settings, context)
        directory = self.root / BINDINGS_DIR_NAME
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{document['binding_id']}.json"
        payload = json.dumps(document, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
        temporary = directory / f".{document['binding_id']}.json.tmp-{uuid.uuid4().hex}"
        with self._artifact_lock(document["graph_id"]):
            try:
                temporary.write_text(payload, encoding="utf-8")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return path

    def _materialize(self, staged: Path, final: Path, *, identity, inputs, binding,
                     toolchain, summary, repository_id, scope_relative) -> dict:
        """Write and validate the artifact in staging, then publish atomically."""
        graph_path = Path(summary.get("graph_path") or "")
        try:
            graph_bytes = graph_path.read_bytes()
        except OSError as exc:
            raise InvalidArtifact([f"build produced no graph file: {exc}"]) from exc
        try:
            graph = json.loads(graph_bytes)
        except ValueError as exc:
            raise InvalidArtifact([f"built graph is not valid JSON: {exc}"]) from exc

        problems = validate_graph_shape(graph)
        admitted = {_normalize(path) for path, _ in inputs["files"]}
        for source in sorted(graph_sources(graph)):
            if source not in admitted:
                problems.append(f"graph cites a source outside the admitted inputs: {source}")
        if summary.get("input_tokens") or summary.get("output_tokens") or \
                summary.get("model_usage") not in (None, "none"):
            problems.append("build summary reports model usage")
        if problems:
            raise InvalidArtifact(problems)

        graph_id = identity["graph_id"]
        vocabulary = derive_vocabulary(graph, graph_id)
        started = time.time()
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "graph_id": graph_id,
            "status": "complete",
            "created_at": started,
            "repository": {"id": repository_id, **binding["repository"]},
            "worktree": binding["worktree"],
            "scope": {"relative": scope_relative, "path": binding["scope"]["path"],
                      "source_map": {"scope_relative": True,
                                     "repository_prefix": "" if scope_relative == "."
                                     else scope_relative + "/"}},
            "binding": {key: binding[key] for key in ("snapshot", "tree", "captured_at")},
            "identity": identity["payload"],
            "inputs": inputs,
            "policy": identity["payload"]["policy"],
            "toolchain": toolchain,
            "build": {
                "mode": "code-only",
                "backend": "none",
                "model_usage": "none",
                "input_tokens": 0,
                "output_tokens": 0,
                "graphify_version": toolchain["version"],
                "duration_seconds": summary.get("duration_seconds"),
                "reused": False,
            },
            "graph": {
                "sha256": _sha256_bytes(graph_bytes),
                "format": detect_format(graph),
                "node_count": len(graph.get("nodes") or []),
                "edge_count": len(graph.get("edges") if isinstance(graph.get("edges"), list)
                                  else graph.get("links") or []),
                "sources": sorted(graph_sources(graph)),
            },
            "vocabulary": {
                "sha256": None,  # filled below, over the serialized sidecar
                "counts": vocabulary["counts"],
            },
            "coverage": {
                "indexed_files": inputs["counts"]["indexed_files"],
                "skipped": inputs["skipped"],
                "counts": inputs["counts"],
                "notes": "unsupported or skipped inputs are reported, not indexed; "
                         "documents and non-code files are outside the code-only corpus",
            },
        }

        staged.mkdir(parents=True, exist_ok=True)
        vocabulary_bytes = (json.dumps(vocabulary, sort_keys=True, ensure_ascii=False,
                                       indent=2) + "\n").encode("utf-8")
        manifest["vocabulary"]["sha256"] = _sha256_bytes(vocabulary_bytes)
        (staged / "graph.json").write_bytes(graph_bytes)
        (staged / "vocabulary.json").write_bytes(vocabulary_bytes)
        (staged / "manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        for name in ("graph.json", "vocabulary.json", "manifest.json"):
            fd = os.open(staged / name, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        validate_artifact(staged, expected_identity=identity["payload"])

        final.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.rename(staged, final)
        except FileNotFoundError:
            # A concurrent prune may have removed the (then empty) scope
            # directory between the mkdir above and this rename: recreate it
            # and retry once (A2).
            final.parent.mkdir(parents=True, exist_ok=True)
            os.rename(staged, final)
        except OSError as exc:
            if not final.exists():
                raise
            # Another holder published first (or a foreign directory sits
            # there): never replace what exists; validate and reuse or refuse.
            existing = validate_artifact(final, expected_identity=identity["payload"])
            shutil.rmtree(staged, ignore_errors=True)
            return existing
        _fsync_directory(final.parent)
        return manifest


def _fsync_directory(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _commit_timestamp(folder: Folder, commit: str) -> float:
    """Committer time of an already captured snapshot commit."""
    try:
        return float(run_git(folder.root, "show", "-s", "--format=%ct", commit))
    except (RuntimeError, ValueError, OSError):
        return time.time()
