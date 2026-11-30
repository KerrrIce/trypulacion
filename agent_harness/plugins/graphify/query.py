"""Pure, bounded, read-only graph queries (stage 3).

One query helper shared by the manager CLI (``trypulacion graph query``),
headless managers and — in stage 4 — the selected Pi ``graph_query`` tool. It
consumes a controller-created binding document
(:data:`agent_harness.graph.BINDING_SCHEMA`), validates the published artifact
through the pure stage-2 reader, and answers a bounded neighborhood query
through the stage-1 adapter's tested Graphify loader/traversal surface.

This module is deliberately self-contained and side-effect free:

* it never imports or instantiates the controller ``Store``, the CLI, the
  worker, the engine or any provider;
* it creates, modifies and deletes nothing under the runtime, the published
  artifact or the source tree;
* it never creates Git snapshots; the only Git commands it can cause are the
  read-only ``ls-files``/``rev-parse`` calls of the stage-2 working-tree
  scan, run with ``GIT_OPTIONAL_LOCKS=0``;
* every outcome — a bad binding, a corrupt or foreign artifact, a timeout,
  an over-budget envelope — is a structured status in the returned document,
  never a traceback.

The serialized response is always valid JSON within the binding's byte cap:
whole node/edge records are dropped (edges first, then the farthest non-seed
nodes; seeds and their provenance last) until both the estimated token budget
and the hard byte limit hold, and a result whose minimal envelope cannot fit
is reported as ``over_limit`` rather than emitted broken.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from ...folder import Folder
from .graph import (
    BINDING_CONTEXTS,
    BINDING_SCHEMA,
    InvalidArtifact,
    binding_id,
    binding_summary,
    read_artifact,
    working_state,
)
from .adapter import (
    SUPPORTED_GRAPHIFY_VERSIONS,
    GraphifyAdapter,
    GraphifyError,
    GraphifyTimeout,
)

__all__ = [
    "QUERY_RESULT_SCHEMA",
    "run_query",
]

#: Versioned schema of the structured query response.
QUERY_RESULT_SCHEMA = "agent-manager-graph-query/1"

# Hard query caps (the binding's own limits can only tighten them further).
MAX_QUESTION_CHARS = 2000
MAX_SEEDS = 8
MIN_DEPTH, MAX_DEPTH = 1, 4
#: Pre-bounding caps handed to the adapter; the byte/token bounding below is
#: the authoritative response limit.
ADAPTER_MAX_NODES = 200
ADAPTER_MAX_EDGES = 600
#: Paths listed per change class in a staleness report (counts stay exact).
STALE_PATHS_LISTED = 20
#: Entries kept per skipped-coverage list inside a response (counts stay exact).
SKIPPED_LISTED = 10

_ADAPTER_OK = ("ok", "no_match", "ambiguous")
_ADAPTER_CORRUPT = ("malformed_graph", "unsupported_graph_format",
                    "escaping_source_path", "graph_not_found")
NOTE = ("graph results are navigation hints, not test or review evidence; "
        "verify important findings against the cited files and run the "
        "normal acceptance checks")
TOKENS_NOTE = "tokens_estimate is ceil(serialized utf-8 bytes / 4), an estimate"


# --------------------------------------------------------------------------
# Binding loading and validation
# --------------------------------------------------------------------------


def _hex64(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(character in "0123456789abcdef" for character in value))


def _validate_binding(document) -> list[str]:
    """Structural problems of a binding document (never raises)."""
    problems = []
    if not isinstance(document, dict):
        return ["binding is not a JSON object"]
    if document.get("schema") != BINDING_SCHEMA:
        problems.append(f"unsupported binding schema: {document.get('schema')!r}")
    checks = [
        ("graph_id", str, True), ("artifact", str, True),
        ("snapshot", str, True), ("tree", str, True), ("python", str, True),
        ("toolchain_version", str, True), ("captured_at", (int, float), False),
    ]
    for name, kinds, nonempty in checks:
        value = document.get(name)
        if not isinstance(value, kinds) or isinstance(value, bool):
            problems.append(f"binding {name} must be "
                            + ("a string" if kinds is str else "a number"))
        elif nonempty and not value:
            problems.append(f"binding {name} must not be empty")
    if isinstance(document.get("captured_at"), (int, float)) \
            and not isinstance(document.get("captured_at"), bool) \
            and document["captured_at"] < 0:
        problems.append("binding captured_at must not be negative")
    if not _hex64(document.get("corpus_digest")):
        problems.append("binding corpus_digest is not a sha256 hex digest")
    if document.get("context") not in BINDING_CONTEXTS:
        problems.append(f"binding context must be one of {', '.join(BINDING_CONTEXTS)}")
    repository = document.get("repository")
    if not isinstance(repository, dict) or not isinstance(repository.get("id"), str) \
            or not repository["id"]:
        problems.append("binding repository must name a repository id")
    worktree = document.get("worktree")
    if not isinstance(worktree, dict) or not isinstance(worktree.get("root"), str) \
            or not worktree["root"]:
        problems.append("binding worktree must name a root path")
    scope = document.get("scope")
    if not isinstance(scope, dict) or not isinstance(scope.get("relative"), str) \
            or not scope["relative"] or not isinstance(scope.get("path"), str):
        problems.append("binding scope must name relative and absolute paths")
    limits = document.get("query_limits")
    if not isinstance(limits, dict):
        problems.append("binding query_limits must be an object")
    else:
        for key in ("budget_tokens", "max_bytes"):
            value = limits.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                problems.append(f"binding query_limits.{key} must be a positive whole number")
        value = limits.get("timeout_seconds")
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            problems.append("binding query_limits.timeout_seconds must be a positive number")
    expected = None
    if isinstance(document.get("graph_id"), str) and isinstance(document.get("snapshot"), str) \
            and isinstance(scope := document.get("scope"), dict) \
            and isinstance(scope.get("relative"), str) \
            and document.get("context") in BINDING_CONTEXTS:
        expected = binding_id(document["graph_id"], document["snapshot"],
                              scope["relative"], document["context"])
    if not isinstance(document.get("binding_id"), str) or not document["binding_id"]:
        problems.append("binding needs a binding id")
    elif expected is not None and document["binding_id"] != expected:
        problems.append("binding id does not match its graph, snapshot, scope and context")
    return problems


def _load_binding(binding):
    """Return ``(document, problems)``; problems is empty iff usable."""
    if isinstance(binding, (str, Path)):
        path = Path(binding)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, [f"binding file not found: {path}"]
        except OSError as exc:
            return None, [f"binding file is unreadable: {exc}"]
        try:
            document = json.loads(raw)
        except ValueError as exc:
            return None, [f"binding file is not valid JSON: {exc}"]
    elif isinstance(binding, dict):
        document = binding
    else:
        return None, [f"binding must be a document or a file path, not {type(binding).__name__}"]
    problems = _validate_binding(document)
    return (None, problems) if problems else (document, [])


# --------------------------------------------------------------------------
# Read-only helpers
# --------------------------------------------------------------------------


@contextmanager
def _git_optional_locks_disabled():
    """Run read-only git child commands without opportunistic lock files."""
    saved = os.environ.get("GIT_OPTIONAL_LOCKS")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("GIT_OPTIONAL_LOCKS", None)
        else:
            os.environ["GIT_OPTIONAL_LOCKS"] = saved


def _estimate_tokens(data: bytes) -> int:
    return math.ceil(len(data) / 4)


def _serialize(document: dict) -> bytes:
    return json.dumps(document, ensure_ascii=False, default=str).encode("utf-8")


def _clamp_question(question, warnings):
    if len(question) > MAX_QUESTION_CHARS:
        warnings.append(f"question truncated to {MAX_QUESTION_CHARS} characters")
        return question[:MAX_QUESTION_CHARS]
    return question


def _clamp_seeds(seeds, warnings):
    values = []
    for seed in seeds:
        if not isinstance(seed, str):
            raise ValueError("every seed must be a string")
        if seed.strip():
            values.append(seed)
    if len(values) > MAX_SEEDS:
        warnings.append(f"seeds truncated to the first {MAX_SEEDS}")
        values = values[:MAX_SEEDS]
    return values


def _coverage_summary(manifest: dict) -> dict:
    coverage = manifest.get("coverage") or {}
    counts = coverage.get("counts") or {}
    skipped = coverage.get("skipped") or {}
    trimmed = {}
    for key, value in sorted(skipped.items()):
        if isinstance(value, dict) and isinstance(value.get("paths"), list):
            trimmed[key] = {"paths": value["paths"][:SKIPPED_LISTED],
                            "count": value.get("count", len(value["paths"]))}
        elif isinstance(value, dict):
            entries = dict(sorted(value.items())[:SKIPPED_LISTED])
            trimmed[key] = entries
    return {
        "mode": (manifest.get("build") or {}).get("mode", "code-only"),
        "counts": counts,
        "skipped": trimmed,
        "note": coverage.get("notes"),
    }


def _source_index(manifest: dict):
    files = {}
    for entry in (manifest.get("inputs") or {}).get("files") or []:
        if isinstance(entry, (list, tuple)) and len(entry) == 2 \
                and isinstance(entry[0], str):
            files[entry[0]] = entry[1]
    scope = manifest.get("scope") or {}
    prefix = (scope.get("source_map") or {}).get("repository_prefix", "")
    return files, prefix


def _sources_for(records, files: dict, prefix: str) -> list:
    cited, seen = [], set()
    for record in records:
        if not isinstance(record, dict):
            continue
        source = record.get("source_file")
        if not source or source in seen:
            continue
        seen.add(source)
        cited.append({
            "scope_relative": source,
            "repository_relative": prefix + source,
            "sha256": files.get(source),
        })
    return sorted(cited, key=lambda entry: entry["scope_relative"])


# --------------------------------------------------------------------------
# Freshness
# --------------------------------------------------------------------------


def _scan_working_state(binding: dict, manifest: dict, working_root) -> dict:
    root = working_root or (binding.get("worktree") or {}).get("root")
    try:
        folder = Folder(root)
    except (ValueError, OSError) as exc:
        return {"state": "uncertain",
                "reason": f"checkout {root!r} is not readable as a Git repository: {exc}"}
    try:
        with _git_optional_locks_disabled():
            scan = working_state(folder, manifest)
    except (RuntimeError, OSError) as exc:
        return {"state": "uncertain", "reason": f"working tree scan failed: {exc}"}
    return {"state": scan["status"], "scan": scan}


def _combine_freshness(binding: dict, before: dict, after: dict) -> dict:
    snapshot = binding.get("snapshot")
    if binding.get("context") == "immutable_export":
        return {"state": "matches_reviewed_snapshot", "snapshot": snapshot,
                "context": "immutable_export"}
    for scan in (before, after):
        if scan.get("state") == "uncertain":
            return {"state": "uncertain", "snapshot": snapshot,
                    "reason": scan.get("reason") or "the working tree scan was uncertain",
                    "note": "graph-wide freshness could not be established"}
    changed = after if after.get("state") == "changed" else \
        before if before.get("state") == "changed" else None
    if changed is not None:
        scan = changed["scan"]
        return {
            "state": "stale_for_working_tree",
            "snapshot": snapshot,
            "tree": binding.get("tree"),
            "counts": {"added": len(scan.get("added") or []),
                       "removed": len(scan.get("removed") or []),
                       "changed": len(scan.get("changed") or [])},
            "added": (scan.get("added") or [])[:STALE_PATHS_LISTED],
            "removed": (scan.get("removed") or [])[:STALE_PATHS_LISTED],
            "changed": (scan.get("changed") or [])[:STALE_PATHS_LISTED],
            "digest": scan.get("digest"),
            "indexed_digest": scan.get("base_digest"),
            "note": "results describe the indexed snapshot; treat them as "
                    "baseline navigation",
        }
    if before.get("state") == "match" and after.get("state") == "match":
        first = (before.get("scan") or {}).get("digest")
        second = (after.get("scan") or {}).get("digest")
        if first == second:
            return {"state": "matches_working_tree", "snapshot": snapshot,
                    "digest": second,
                    "indexed_digest": (before.get("scan") or {}).get("base_digest")}
        return {"state": "uncertain", "snapshot": snapshot,
                "reason": "the working tree changed while the query ran",
                "note": "graph-wide freshness could not be established"}
    return {"state": "uncertain", "snapshot": snapshot,
            "reason": "the two working-tree scans disagreed",
            "note": "graph-wide freshness could not be established"}


# --------------------------------------------------------------------------
# Bounding
# --------------------------------------------------------------------------


def _finalize_bounding(document: dict) -> bytes:
    """Set the self-describing bounding numbers, then serialize once stable."""
    bounding = document["bounding"]
    for _ in range(4):
        data = _serialize(document)
        tokens = _estimate_tokens(data)
        if bounding["tokens_estimate"] == tokens and \
                bounding["serialized_bytes"] == len(data):
            return data
        bounding["tokens_estimate"] = tokens
        bounding["serialized_bytes"] = len(data)
    return _serialize(document)


def _bound_result(core: dict, seed_records, nodes, edges, files, prefix,
                  budget_tokens: int, max_bytes: int):
    """Assemble and bound the response. Returns ``(document, over_limit)``."""
    kept_seeds = [dict(record) for record in seed_records]
    kept_nodes = [dict(record) for record in nodes]
    kept_edges = [dict(record) for record in edges]
    seed_ids = {record.get("id") for record in kept_seeds}
    dropped = {"nodes": 0, "edges": 0}

    def build() -> tuple[dict, bytes]:
        document = dict(core)
        document["seeds"] = kept_seeds
        document["nodes"] = kept_nodes
        document["edges"] = kept_edges
        document["sources"] = _sources_for(kept_seeds + kept_nodes + kept_edges,
                                           files, prefix)
        document["bounding"] = {
            "budget_tokens": budget_tokens,
            "max_bytes": max_bytes,
            "tokens_estimate": 0,
            "tokens_estimate_is_estimate": True,
            "tokens_note": TOKENS_NOTE,
            "serialized_bytes": 0,
            "truncated": dropped["nodes"] + dropped["edges"] > 0,
            "dropped": dict(dropped),
        }
        return document, _finalize_bounding(document)

    while True:
        document, data = build()
        if len(data) <= max_bytes and _estimate_tokens(data) <= budget_tokens:
            return document, False
        # Drop whole records, lowest priority first: edges, then the
        # farthest non-seed nodes. Seeds and their provenance stay.
        if kept_edges:
            kept_edges.pop()
            dropped["edges"] += 1
            continue
        index = next((position for position in range(len(kept_nodes) - 1, -1, -1)
                      if kept_nodes[position].get("id") not in seed_ids), None)
        if index is None:
            return document, True
        removed = kept_nodes.pop(index)
        dropped["nodes"] += 1
        node_id = removed.get("id")
        before = len(kept_edges)
        kept_edges = [edge for edge in kept_edges
                      if edge.get("source") != node_id and edge.get("target") != node_id]
        dropped["edges"] += before - len(kept_edges)


# --------------------------------------------------------------------------
# The query helper
# --------------------------------------------------------------------------


def _failure(status: str, problems, *, binding=None, extra=None) -> dict:
    message = "; ".join(str(problem) for problem in problems if problem is not None)
    document = {
        "schema": QUERY_RESULT_SCHEMA,
        "status": status,
        "message": message[:2000] or status,
    }
    if binding:
        document["binding"] = binding_summary(binding)
        document["graph_id"] = binding.get("graph_id")
    if extra:
        document.update(extra)
    document["note"] = NOTE
    return document


def run_query(binding, *, question=None, seeds=(), mode="bfs", depth=2,
              budget_tokens=None, max_bytes=None, working_root=None, python=None) -> dict:
    """Answer one bounded, read-only neighborhood query through a binding.

    ``binding`` is a binding document (``agent-manager-graph-binding/1``) or a
    path to one. Returns a structured ``agent-manager-graph-query/1``
    document; every refusal (``invalid_binding``, ``corrupt_graph``,
    ``binding_mismatch``, ``incompatible_graph``, ``timeout``,
    ``query_failed``, ``over_limit``) and every graph-level outcome
    (``ok``, ``no_match``, ``ambiguous``) is a status in the document, never
    an exception. Freshness is reported per the binding's context; a
    ``working_tree`` binding is scanned before and after the query.
    ``python`` overrides the binding's interpreter: callers holding operator
    configuration pass it, so a binding file from an untrusted location can
    never choose the executable.
    """
    document, problems = _load_binding(binding)
    if document is None:
        return _failure("invalid_binding", problems)

    warnings: list[str] = []
    if question is not None and not isinstance(question, str):
        return _failure("invalid_query", ["question must be a string"], binding=document)
    if not isinstance(seeds, (list, tuple)):
        return _failure("invalid_query", ["seeds must be a list of strings"], binding=document)
    try:
        seeds = _clamp_seeds(list(seeds), warnings)
    except ValueError as exc:
        return _failure("invalid_query", [str(exc)], binding=document)
    if question is None and not seeds:
        return _failure("invalid_query", ["a query needs a question or at least one seed"],
                        binding=document)
    if question is not None and not question.strip():
        return _failure("invalid_query", ["question must not be blank"], binding=document)
    if mode not in ("bfs", "dfs"):
        return _failure("invalid_query", [f"unsupported traversal mode: {mode!r}"], binding=document)
    if not isinstance(depth, int) or isinstance(depth, bool):
        return _failure("invalid_query", ["depth must be an integer"], binding=document)
    if not MIN_DEPTH <= depth <= MAX_DEPTH:
        warnings.append(f"depth clamped to {min(max(depth, MIN_DEPTH), MAX_DEPTH)}")
    depth = min(max(depth, MIN_DEPTH), MAX_DEPTH)
    if question is not None:
        question = _clamp_question(question, warnings)

    limits = document["query_limits"]
    if budget_tokens is None:
        budget_tokens = limits["budget_tokens"]
    elif not isinstance(budget_tokens, int) or isinstance(budget_tokens, bool) or budget_tokens < 1:
        return _failure("invalid_query", ["budget_tokens must be a positive whole number"],
                        binding=document)
    else:
        budget_tokens = min(budget_tokens, limits["budget_tokens"])
    if max_bytes is None:
        max_bytes = limits["max_bytes"]
    elif not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
        return _failure("invalid_query", ["max_bytes must be a positive whole number"],
                        binding=document)
    else:
        max_bytes = min(max_bytes, limits["max_bytes"])

    # Read and validate the published artifact (pure reader, no Store). A
    # missing artifact directory means the graph was pruned (or otherwise
    # deleted) after the binding was written: say so, and point at prepare.
    if not Path(document["artifact"]).is_dir():
        return _failure("corrupt_graph", [
            f"the graph artifact is missing: {document['artifact']} was pruned or "
            "deleted; run `graph prepare` again to rebuild it"], binding=document)
    try:
        artifact = read_artifact(document["artifact"])
    except InvalidArtifact as exc:
        return _failure("corrupt_graph", exc.problems, binding=document)
    except OSError as exc:
        return _failure("corrupt_graph", [f"artifact is unreadable: {exc}"], binding=document)
    manifest = artifact["manifest"]

    mismatches = []
    if manifest.get("graph_id") != document["graph_id"]:
        mismatches.append("the artifact belongs to a different graph")
    if (manifest.get("repository") or {}).get("id") != document["repository"]["id"]:
        mismatches.append("the artifact belongs to a different repository")
    if (manifest.get("scope") or {}).get("relative") != document["scope"]["relative"]:
        mismatches.append("the artifact covers a different scope")
    toolchain_version = (manifest.get("identity") or {}).get("toolchain", {}).get("version")
    if toolchain_version != document["toolchain_version"]:
        mismatches.append("the artifact was built by a different toolchain version")
    if (manifest.get("identity") or {}).get("corpus_digest") != document["corpus_digest"]:
        mismatches.append("the artifact indexes a different corpus")
    if mismatches:
        return _failure("binding_mismatch", mismatches, binding=document,
                        extra={"artifact": document["artifact"]})
    if toolchain_version not in SUPPORTED_GRAPHIFY_VERSIONS:
        return _failure("incompatible_graph", [
            f"graphifyy {toolchain_version!r} is not a tested adapter version "
            f"(supported: {', '.join(SUPPORTED_GRAPHIFY_VERSIONS)})"], binding=document)

    coverage = _coverage_summary(manifest)
    skipped_counts = coverage["counts"]
    skipped_total = sum(value for key, value in skipped_counts.items()
                        if key.startswith("skipped_") and isinstance(value, int))
    if skipped_total:
        warnings.append(f"coverage: {skipped_total} input(s) not indexed "
                        f"(unsupported, oversized or symlinked); see coverage.skipped")

    # Freshness, part one: scan before the query for mutable checkouts.
    scan_before = (None if document["context"] == "immutable_export"
                   else _scan_working_state(document, manifest, working_root))

    adapter = GraphifyAdapter(python=python or document["python"],
                              query_timeout=limits["timeout_seconds"])
    try:
        response = adapter.query(
            Path(document["artifact"]) / "graph.json",
            question=question, seeds=list(seeds), mode=mode, depth=depth,
            max_nodes=ADAPTER_MAX_NODES, max_edges=ADAPTER_MAX_EDGES,
        )
    except GraphifyTimeout as exc:
        return _failure("timeout", [str(exc)], binding=document)
    except (GraphifyError, OSError, ValueError) as exc:
        return _failure("query_failed", [f"{type(exc).__name__}: {exc}"], binding=document)

    status = response.get("status")
    if status not in _ADAPTER_OK + _ADAPTER_CORRUPT + ("unsupported_version",
                                                       "error", "protocol_error"):
        return _failure("query_failed", [f"unknown adapter status: {status!r}"],
                        binding=document)
    if status == "unsupported_version":
        return _failure("incompatible_graph", [response.get("message")], binding=document)
    if status in _ADAPTER_CORRUPT:
        return _failure("corrupt_graph", [response.get("message")], binding=document)
    if status in ("error", "protocol_error"):
        return _failure("query_failed", [response.get("message")], binding=document)

    # Freshness, part two: rescan and combine.
    scan_after = (None if document["context"] == "immutable_export"
                  else _scan_working_state(document, manifest, working_root))
    freshness = _combine_freshness(document, scan_before or {}, scan_after or {})
    if freshness["state"] in ("stale_for_working_tree", "uncertain"):
        warnings.append(f"freshness: {freshness['state']} "
                        f"(indexed snapshot {document['snapshot']})")

    core = {
        "schema": QUERY_RESULT_SCHEMA,
        "status": status,
        "graph_id": document["graph_id"],
        "artifact": document["artifact"],
        "binding": binding_summary(document),
        "coverage": coverage,
        "query": {
            "question": question,
            "terms": response.get("query", {}).get("terms") or [],
            "seeds": list(seeds),
            "mode": mode,
            "depth": depth,
        },
        "message": response.get("message"),
        "unresolved_seeds": response.get("unresolved_seeds") or [],
        "ambiguous_seeds": response.get("ambiguous_seeds") or [],
        "freshness": freshness,
        "warnings": warnings,
        "note": NOTE,
    }
    files, prefix = _source_index(manifest)
    bounded, over_limit = _bound_result(
        core,
        response.get("seeds") or [],
        response.get("nodes") or [],
        response.get("edges") or [],
        files, prefix, budget_tokens, max_bytes,
    )
    if over_limit:
        return _failure("over_limit", [
            f"even the minimal result (seeds and provenance alone) exceeds the "
            f"{budget_tokens}-token / {max_bytes}-byte limit"], binding=document)
    data = _finalize_bounding(bounded)
    if len(data) > max_bytes or _estimate_tokens(data) > budget_tokens:
        return _failure("over_limit", [
            "the minimal bounded result still exceeds the configured limit"],
            binding=document)
    return json.loads(data.decode("utf-8"))


# --------------------------------------------------------------------------
# Command-line entry (also the stage-4 Pi tool entry point)
# --------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m agent_harness.graph_query",
        description="Bounded read-only Graphify query through a controller binding")
    parser.add_argument("--binding", required=True, metavar="FILE",
                        help="binding document (agent-manager-graph-binding/1)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--question", metavar="TEXT")
    target.add_argument("--seed", action="append", default=[], dest="seeds",
                        metavar="SYMBOL", help="exact node id, label or file path")
    parser.add_argument("--mode", choices=("bfs", "dfs"), default="bfs")
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--budget-tokens", type=int, dest="budget_tokens")
    parser.add_argument("--max-bytes", type=int, dest="max_bytes")
    parser.add_argument("--working-root", metavar="DIR",
                        help="checkout to check freshness against (default: the binding's)")
    args = parser.parse_args(argv)
    try:
        result = run_query(
            args.binding, question=args.question, seeds=args.seeds, mode=args.mode,
            depth=args.depth, budget_tokens=args.budget_tokens,
            max_bytes=args.max_bytes, working_root=args.working_root,
        )
    except Exception as exc:  # never emit a traceback from the entry point
        result = _failure("query_failed", [f"{type(exc).__name__}: {exc}"])
    sys.stdout.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
