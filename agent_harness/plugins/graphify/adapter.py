"""Compatibility-isolated adapter for the installed Graphify distribution.

Stage 1 of the Graphify integration plan (docs/plans/GRAPHIFY_INTEGRATION_PLAN.md).
The harness never imports ``graphify`` directly: it runs the operator-configured
interpreter (a separate virtual environment with the ``graphifyy`` distribution)
as a subprocess. This module owns the entire compatibility surface:

* ``extract()`` drives the installed CLI's verified code-only path
  (``graphify extract <dir> --code-only --no-cluster --out <staging>``) with
  ``GRAPHIFY_BACKEND=none`` and every provider credential scrubbed from the
  child environment, so a build can never become a model call.
* ``query()`` runs a small embedded bootstrap inside the same interpreter that
  uses Graphify's own loader, scorer, seed resolver and BFS/DFS traversal
  (``graphify.serve`` / ``graphify.affected`` private API, pinned by version and
  probed for presence) and answers with structured JSON. It never touches the
  CLI query path, so no ``cache/last_query_stamp`` query stamp and no opt-in
  query log can be written.

Identifiers and citations are scope-relative: extraction runs with the indexed
directory as the scan root, so node ids (``lib_core_helper``), ``source_file``
values (``lib/core.py``) and ``source_location`` values stay identical when the
snapshot export is relocated. Graphs that cite absolute or escaping source
paths are rejected.

The tested adapter surface covers graphifyy **0.9.92**, **0.9.96** and
**0.9.97** (audited in docs/GRAPHIFY_COMPATIBILITY.md); any other installed
version fails closed with ``GraphifyUnsupported`` / an
``unsupported_version`` query status. New versions follow the "Adding a
Graphify version" checklist in docs/INTEGRATIONS.md.

Later stages build on this contract: stage 2 owns storage/identity, stage 3 the
bounded query helper. Keep this adapter small; do not add controller storage,
CLI or workflow concerns here.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from ...graph_config import DEFAULT_BUILD_TIMEOUT, DEFAULT_GRAPHIFY_PYTHON, DEFAULT_QUERY_TIMEOUT

__all__ = [
    "DEFAULT_GRAPHIFY_PYTHON",
    "OUTPUT_DIR_NAME",
    "QUERY_SCHEMA",
    "SUPPORTED_GRAPHIFY_VERSIONS",
    "ExtractionError",
    "GraphifyAdapter",
    "GraphifyError",
    "GraphifyTimeout",
    "GraphifyUnavailable",
    "GraphifyUnsupported",
]

#: Operator-installed interpreter for the graphifyy distribution (uv tool
#: env). One source (6b OCR review carry-over): core graph_config owns the
#: default; the import above re-exports it, the plugin never redefines it.

#: Installed graphifyy versions with a tested adapter surface: 0.9.92,
#: 0.9.96 and 0.9.97, all audited in docs/GRAPHIFY_COMPATIBILITY.md (see the
#: "Adding a Graphify version" checklist in docs/INTEGRATIONS.md before
#: widening this tuple). A different version fails closed with
#: ``GraphifyUnsupported`` / an ``unsupported_version`` query status until the
#: surface is re-verified.
SUPPORTED_GRAPHIFY_VERSIONS = ("0.9.92", "0.9.96", "0.9.97")

#: Subdirectory the CLI creates under ``--out`` (``GRAPHIFY_OUT`` scrubbed).
OUTPUT_DIR_NAME = "graphify-out"

#: Versioned schema of the structured query response.
QUERY_SCHEMA = "graphify-query/1"

# Provider credential variables that must never reach a graph build child.
_SCRUB_ENV_KEYS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "MOONSHOT_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "PYTHONPATH",
    "PYTHONHOME",
)

_VERSION_PROBE = "from importlib.metadata import version; print(version('graphifyy'))"

# Fingerprint of the installed distribution itself: version, interpreter python
# version, the parser's code-extension set, resolved dependency versions and a
# digest over the graphify package's own source files. Deliberately free of
# absolute paths so the identity survives relocating the environment.

# Hardened defaults mirroring the plan's proposed profile configuration:
# core graph_config owns them (one source); re-exported for the adapter
# surface that always exposed them.


class GraphifyError(Exception):
    """Base error for adapter failures (never a graph-level query status)."""

    status = "error"


class GraphifyUnavailable(GraphifyError):
    """The configured interpreter is missing or unusable."""

    status = "unavailable"


class GraphifyUnsupported(GraphifyError):
    """The installed graphifyy version is not a tested adapter target."""

    status = "unsupported_version"


class GraphifyTimeout(GraphifyError):
    """A graphify subprocess exceeded its time budget."""

    status = "timeout"


class ExtractionError(GraphifyError):
    """A code-only extraction failed or produced an unusable graph."""

    status = "extraction_failed"


def _tail(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


class GraphifyAdapter:
    """Subprocess adapter around one installed Graphify environment.

    The interpreter must run a tested graphifyy version
    (:data:`SUPPORTED_GRAPHIFY_VERSIONS`); anything else is refused before a
    build or query launches. All methods are offline: no network access, no
    model calls. The child environment drops every ``GRAPHIFY_*`` override
    (including output-dir and query-log redirects) and every provider
    credential, then forces ``GRAPHIFY_BACKEND=none``.
    """

    def __init__(
        self,
        python: str | None = None,
        *,
        supported_versions: tuple[str, ...] = SUPPORTED_GRAPHIFY_VERSIONS,
        build_timeout: float = DEFAULT_BUILD_TIMEOUT,
        query_timeout: float = DEFAULT_QUERY_TIMEOUT,
    ) -> None:
        self.python = os.path.expanduser(python or os.environ.get(
            "AGENT_HARNESS_GRAPHIFY_PYTHON", DEFAULT_GRAPHIFY_PYTHON
        ))
        if isinstance(supported_versions, str):
            supported_versions = (supported_versions,)
        self.supported_versions = tuple(supported_versions)
        self.build_timeout = build_timeout
        self.query_timeout = query_timeout
        self._version_cache: str | None = None

    # ------------------------------------------------------------------ env

    def _child_env(self, git_ceiling: Path | None = None) -> dict[str, str]:
        """Build the subprocess environment: scrubbed, offline, backend=none."""
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GRAPHIFY_") and key not in _SCRUB_ENV_KEYS
        }
        env["GRAPHIFY_BACKEND"] = "none"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if git_ceiling is not None:
            # Keep any incidental git discovery inside the exported scope.
            env["GIT_CEILING_DIRECTORIES"] = str(git_ceiling)
        return env

    def _interpreter(self) -> str:
        path = Path(self.python)
        if not path.is_file():
            raise GraphifyUnavailable(f"Graphify interpreter not found: {self.python}")
        return str(path)

    # ------------------------------------------------------------- version

    def version(self) -> str | None:
        """Installed graphifyy distribution version, or ``None`` if absent."""
        interpreter = self._interpreter()
        try:
            proc = subprocess.run(
                [interpreter, "-c", _VERSION_PROBE],
                capture_output=True,
                text=True,
                env=self._child_env(),
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise GraphifyTimeout(f"graphify version probe timed out: {exc}") from exc
        if proc.returncode != 0:
            return None
        found = proc.stdout.strip()
        return found or None

    def _require_supported(self) -> str:
        if self._version_cache is None:
            self._version_cache = self.version()
        found = self._version_cache
        if found is None:
            raise GraphifyUnsupported(
                f"no graphifyy distribution installed in {self.python}"
            )
        if found not in self.supported_versions:
            raise GraphifyUnsupported(
                f"graphifyy {found} is not a tested adapter version "
                f"(supported: {', '.join(self.supported_versions)})"
            )
        return found

    def toolchain(self) -> dict:
        """Identity of the installed Graphify environment (see the probe below).

        Purely descriptive and offline: the caller folds it into graph identity
        so an extraction can only be reused against the distribution, parser
        and dependency set that produced it. Raises ``GraphifyUnavailable`` for
        an unusable interpreter and ``GraphifyUnsupported`` when graphify
        cannot be imported in it.
        """
        interpreter = self._interpreter()
        try:
            proc = subprocess.run(
                [interpreter, "-c", _TOOLCHAIN_PROBE],
                capture_output=True,
                text=True,
                env=self._child_env(),
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise GraphifyTimeout(f"graphify toolchain probe timed out: {exc}") from exc
        if proc.returncode != 0:
            raise GraphifyUnsupported(
                f"graphify toolchain probe failed (exit {proc.returncode}): "
                f"{_tail(proc.stderr)}"
            )
        try:
            payload = json.loads(proc.stdout)
        except ValueError as exc:
            raise GraphifyError(
                f"graphify toolchain probe returned unparseable output: {exc}: "
                f"{_tail(proc.stdout)}"
            ) from exc
        if not isinstance(payload, dict):
            raise GraphifyError("graphify toolchain probe returned an unexpected shape")
        if payload.get("error"):
            raise GraphifyUnsupported(str(payload["error"]))
        missing = [
            key
            for key in ("version", "python", "code_extensions", "package_digest", "dependencies")
            if key not in payload
        ]
        if missing:
            raise GraphifyError(
                f"graphify toolchain probe is missing keys: {', '.join(missing)}"
            )
        return payload

    # ------------------------------------------------------------ extract

    def extract(self, source: Path, out_dir: Path, *, timeout: float | None = None,
                command_wrapper=None) -> dict:
        """Run code-only extraction of ``source`` into staging ``out_dir``.

        Returns a summary dict with the graph path, format, counts, sorted
        scope-relative sources and zero-token evidence. Raises
        ``ExtractionError`` (with the CLI's message) when the build fails or
        produces no nodes, and refuses any graph that reports token usage or
        cites paths outside the indexed scope.

        ``command_wrapper`` (Task 7a) is the controller's optional sandbox
        wrapper: called as ``wrapper(command, source, out_dir)`` it returns
        ``{"argv": [...], "env": {...}}`` — the extraction command wrapped in
        its launch shape (``sandbox-exec -p <helper profile> ...``) plus any
        environment pins (TMPDIR inside the build's temp root). The timeout
        and every validation stay exactly the unwrapped build's; a wrapper
        that cannot produce a launch raises and the caller holds, never an
        unsandboxed fallback.
        """
        source = Path(source)
        if not source.exists():
            raise ExtractionError(f"path not found: {source}")
        if not source.is_dir():
            raise ExtractionError(f"extraction source is not a directory: {source}")
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        version = self._require_supported()

        command = [
            self._interpreter(),
            "-m",
            "graphify",
            "extract",
            str(source.resolve()),
            "--code-only",
            "--no-cluster",
            "--out",
            str(out_dir.resolve()),
        ]
        started = time.monotonic()
        try:
            command = list(command)
            extra_env = {}
            if command_wrapper is not None:
                supplied = command_wrapper(command, source.resolve(), out_dir.resolve())
                if not isinstance(supplied, dict) or not isinstance(supplied.get("argv"), list) \
                        or not supplied["argv"] or not all(isinstance(part, str)
                                                           for part in supplied["argv"]):
                    raise GraphifyError(
                        "the command wrapper must return {'argv': [...], 'env': {...}}, "
                        f"not {supplied!r}")
                command = list(supplied["argv"])
                extra_env = {str(key): str(value)
                             for key, value in (supplied.get("env") or {}).items()}
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env={**self._child_env(git_ceiling=source.resolve().parent), **extra_env},
                timeout=self.build_timeout if timeout is None else timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise GraphifyTimeout(
                f"graphify extract timed out after "
                f"{self.build_timeout if timeout is None else timeout}s"
            ) from exc
        duration = time.monotonic() - started
        if proc.returncode != 0:
            raise ExtractionError(
                f"graphify extract failed (exit {proc.returncode}): {_tail(proc.stderr)}"
            )

        graph_path = out_dir / OUTPUT_DIR_NAME / "graph.json"
        if not graph_path.is_file():
            raise ExtractionError(
                f"graphify extract produced no graph at {graph_path}: {_tail(proc.stdout)}"
            )
        try:
            graph = json.loads(graph_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ExtractionError(f"extracted graph is not valid JSON: {exc}") from exc
        nodes = graph.get("nodes") or []
        edges = graph.get("edges")
        if not nodes or not isinstance(edges, list):
            raise ExtractionError(
                f"extraction produced no nodes ({graph_path}); the scope may "
                "contain no supported code files"
            )
        input_tokens = graph.get("input_tokens") or 0
        output_tokens = graph.get("output_tokens") or 0
        if input_tokens or output_tokens:
            raise ExtractionError(
                f"code-only build reported model usage "
                f"({input_tokens} in / {output_tokens} out tokens); refusing the graph"
            )
        sources = set()
        for record in nodes + edges:
            source_file = record.get("source_file") or ""
            if source_file:
                parts = Path(source_file.replace("\\", "/")).parts
                if Path(source_file).is_absolute() or ".." in parts:
                    raise ExtractionError(
                        f"extracted graph cites a source path outside the indexed "
                        f"scope: {source_file!r}"
                    )
                sources.add(source_file.replace("\\", "/"))

        return {
            "graph_path": str(graph_path),
            "format": "raw-edges",
            "version": version,
            "node_count": len(nodes),
            "edge_count": len(edges),
            "sources": sorted(sources),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "model_usage": "none",
            "build_mode": "code-only",
            "duration_seconds": round(duration, 3),
            "graph_sha256": hashlib.sha256(
                graph_path.read_bytes()
            ).hexdigest(),
        }

    # -------------------------------------------------------------- query

    def query(
        self,
        graph_path: Path,
        *,
        question: str | None = None,
        seeds: list[str] | tuple[str, ...] = (),
        mode: str = "bfs",
        depth: int = 2,
        max_nodes: int = 200,
        max_edges: int = 600,
    ) -> dict:
        """Bounded neighborhood query over a published graph file.

        Returns the structured ``graphify-query/1`` response. Graph-level
        outcomes (``ok``, ``no_match``, ``ambiguous``, ``unsupported_version``,
        ``malformed_graph``, ``unsupported_graph_format``,
        ``escaping_source_path``, ``graph_not_found``) are statuses in the
        returned dict, never exceptions; only infrastructure failures
        (missing interpreter, timeout, broken protocol, invalid arguments)
        raise. Explicit ``seeds`` (exact node id, unique label or scope-relative
        file path) take precedence over ``question`` keyword matching.
        """
        interpreter = self._interpreter()
        if question is None and not seeds:
            raise ValueError("query needs a question or at least one seed")
        if question is not None:
            if not isinstance(question, str) or not question.strip():
                raise ValueError("question must be a non-empty string")
            if len(question) > 2000:
                raise ValueError("question exceeds the 2000-character limit")
        if not isinstance(seeds, (list, tuple)):
            raise ValueError("seeds must be a list of strings")
        if len(seeds) > 8:
            raise ValueError("at most 8 seeds per query")
        for seed in seeds:
            if not isinstance(seed, str) or not seed.strip():
                raise ValueError("every seed must be a non-empty string")
            if len(seed) > 512:
                raise ValueError("seed values exceed the 512-character limit")
        if mode not in ("bfs", "dfs"):
            raise ValueError(f"unsupported traversal mode: {mode!r} (use bfs or dfs)")
        if not isinstance(depth, int) or isinstance(depth, bool) or not 1 <= depth <= 8:
            raise ValueError("depth must be an integer between 1 and 8")
        if not 1 <= max_nodes <= 2000:
            raise ValueError("max_nodes must be between 1 and 2000")
        if not 1 <= max_edges <= 4000:
            raise ValueError("max_edges must be between 1 and 4000")

        request = {
            "graph": str(Path(graph_path)),
            "question": question,
            "seeds": list(seeds),
            "mode": mode,
            "depth": depth,
            "max_nodes": max_nodes,
            "max_edges": max_edges,
            "supported_versions": list(self.supported_versions),
        }
        try:
            proc = subprocess.run(
                [interpreter, "-c", _QUERY_BOOTSTRAP],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                env=self._child_env(),
                timeout=self.query_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise GraphifyTimeout(
                f"graphify query timed out after {self.query_timeout}s"
            ) from exc
        if proc.returncode != 0:
            raise GraphifyError(
                f"graphify query process failed (exit {proc.returncode}): "
                f"{_tail(proc.stderr)}"
            )
        try:
            response = json.loads(proc.stdout)
        except ValueError as exc:
            raise GraphifyError(
                f"graphify query returned unparseable output: {exc}: {_tail(proc.stdout)}"
            ) from exc
        if not isinstance(response, dict) or response.get("schema") != QUERY_SCHEMA:
            raise GraphifyError(
                f"graphify query returned an unknown response shape: {_tail(proc.stdout)}"
            )
        return response


# Runs inside the installed Graphify interpreter to fingerprint the installed
# distribution (see ``GraphifyAdapter.toolchain``). Prints one JSON object on
# stdout and writes nothing anywhere.
_TOOLCHAIN_PROBE = r'''
import hashlib
import json
import re
import sys
from importlib.metadata import PackageNotFoundError, requires, version
from pathlib import Path

try:
    import graphify
    from graphify.detect import CODE_EXTENSIONS
except Exception as exc:
    print(json.dumps({"error": "graphify import failed: %s: %s" % (type(exc).__name__, exc)}))
    raise SystemExit(0)

count = 0
digest = hashlib.sha256()
root = Path(graphify.__file__).resolve().parent
for path in sorted(root.rglob("*.py")):
    relative = path.relative_to(root).as_posix()
    file_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    digest.update(relative.encode("utf-8"))
    digest.update(b"\0")
    digest.update(file_digest.encode("ascii"))
    digest.update(b"\0")
    count += 1

dependencies = []
for requirement in requires("graphifyy") or []:
    spec, _, marker = requirement.partition(";")
    if "extra ==" in marker or "extra==" in marker:
        continue  # optional extras are not part of the code-only toolchain
    name = re.split(r"[<>=!~\[\s]", spec.strip())[0]
    try:
        found = version(name)
    except PackageNotFoundError:
        found = None
    dependencies.append([name, found])

print(json.dumps({
    "version": version("graphifyy"),
    "python": sys.version.split()[0],
    "code_extensions": sorted(CODE_EXTENSIONS),
    "package_file_count": count,
    "package_digest": digest.hexdigest(),
    "dependencies": sorted(dependencies),
}, sort_keys=True))
'''

# Runs inside the installed Graphify interpreter. Reads one JSON request from
# stdin, prints one JSON response on stdout, writes nothing anywhere. Private
# graphify API use is guarded by a version check plus a presence probe.
_QUERY_BOOTSTRAP = r'''
import json
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

SCHEMA = "graphify-query/1"
_SERVE_API = (
    "_read_graph", "_score_query", "_pick_seeds", "_bfs", "_dfs",
    "_traversal_view", "_query_terms", "find_node_ambiguity",
)


def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    sys.stdout.flush()


def fail(status, message, **extra):
    payload = {
        "schema": SCHEMA,
        "status": status,
        "message": message,
        "seeds": [],
        "unresolved_seeds": [],
        "ambiguous_seeds": [],
        "nodes": [],
        "edges": [],
        "truncated": False,
    }
    payload.update(extra)
    emit(payload)
    sys.exit(0)


def read_request():
    try:
        return json.load(sys.stdin)
    except Exception as exc:
        fail("protocol_error", "could not parse adapter request: %s" % exc)


def check_version(req):
    from importlib.metadata import version
    try:
        found = version("graphifyy")
    except Exception:
        found = None
    supported = list(req.get("supported_versions") or [])
    if found is None:
        fail("unsupported_version",
             "the interpreter has no graphifyy distribution installed")
    if found not in supported:
        fail("unsupported_version",
             "graphifyy %s is not a tested adapter version (supported: %s)"
             % (found, ", ".join(supported)))
    return found


def check_api_surface():
    missing = []
    try:
        from graphify import serve
    except Exception as exc:
        fail("unsupported_version", "graphify import failed: %s" % exc)
    for name in _SERVE_API:
        if not hasattr(serve, name):
            missing.append("serve.%s" % name)
    try:
        from graphify.affected import resolve_seed  # noqa: F401
    except Exception as exc:
        fail("unsupported_version", "graphify.affected import failed: %s" % exc)
    if missing:
        fail("unsupported_version",
             "graphify API surface changed; missing: %s" % ", ".join(sorted(missing)))


def escaping(path_text):
    if not path_text or not isinstance(path_text, str):
        return False
    posix = PurePosixPath(path_text)
    if posix.is_absolute() or PureWindowsPath(path_text).is_absolute():
        return True
    parts = list(posix.parts)
    parts.extend(part for part in path_text.split("\\") if part == "..")
    return ".." in parts


def load_and_validate(path_text):
    path = Path(path_text)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        fail("graph_not_found", "graph file not found: %s" % path)
    except OSError as exc:
        fail("graph_not_found", "graph file unreadable: %s" % exc)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        fail("malformed_graph", "graph is not valid JSON (%s)" % exc)
    if not isinstance(data, dict):
        fail("malformed_graph", "graph is not a JSON object")
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        fail("malformed_graph", "graph 'nodes' must be a non-empty list")
    ids = set()
    for node in nodes:
        if not isinstance(node, dict):
            fail("malformed_graph", "graph node entries must be objects")
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            fail("malformed_graph", "every graph node needs a non-empty string id")
        if node_id in ids:
            fail("malformed_graph", "duplicate node id in graph: %s" % node_id)
        ids.add(node_id)
        if escaping(node.get("source_file")):
            fail("escaping_source_path",
                 "node %s cites a source path outside the indexed scope: %r"
                 % (node_id, node.get("source_file")))
    if "links" in data:
        edge_items, graph_format = data["links"], "node-link"
    elif "edges" in data:
        edge_items, graph_format = data["edges"], "raw-edges"
    else:
        fail("unsupported_graph_format",
             "graph has neither a 'links' nor an 'edges' list")
    if not isinstance(edge_items, list):
        fail("malformed_graph", "graph edges must be a list")
    for edge in edge_items:
        if not isinstance(edge, dict):
            fail("malformed_graph", "graph edge entries must be objects")
        for endpoint in ("source", "target"):
            if edge.get(endpoint) not in ids:
                fail("malformed_graph",
                     "graph edge references missing node %r" % edge.get(endpoint))
        if escaping(edge.get("source_file")):
            fail("escaping_source_path",
                 "edge %s->%s cites a source path outside the indexed scope: %r"
                 % (edge.get("source"), edge.get("target"), edge.get("source_file")))
    return graph_format


def node_record(graph, node_id, seed=False):
    data = graph.nodes[node_id]
    record = {
        "id": node_id,
        "label": data.get("label") or node_id,
        "source_file": data.get("source_file") or "",
        "source_location": data.get("source_location") or "",
        "origin": data.get("_origin") or "",
        "kind": data.get("file_type") or "",
        "seed": bool(seed),
    }
    for key in ("community", "confidence", "confidence_score", "weight", "type"):
        if key in data:
            record[key] = data[key]
    return record


def edge_records(view, u, v):
    data = view.get_edge_data(u, v)
    if not data:
        return []
    attrs_list = list(data.values()) if view.is_multigraph() else [data]
    records = []
    for attrs in attrs_list:
        if not isinstance(attrs, dict):
            continue
        record = {
            "source": attrs.get("_src", u),
            "target": attrs.get("_tgt", v),
            "relation": attrs.get("relation") or "",
            "origin": attrs.get("_origin") or "",
        }
        for key in ("confidence", "confidence_score", "context",
                    "source_file", "source_location", "weight"):
            if key in attrs:
                record[key] = attrs[key]
        records.append(record)
    return records


def main():
    req = read_request()
    found = check_version(req)
    check_api_surface()
    from graphify import serve
    from graphify.affected import resolve_seed

    graph_path = req["graph"]
    graph_format = load_and_validate(graph_path)
    try:
        graph = serve._read_graph(graph_path)
    except ValueError as exc:
        fail("malformed_graph", "graphify refused to load the graph: %s" % exc)
    except Exception as exc:
        fail("malformed_graph",
             "graphify could not load the graph: %s: %s" % (type(exc).__name__, exc))

    mode = req["mode"]
    depth = req["depth"]
    question = req.get("question")
    seed_values = [str(value) for value in (req.get("seeds") or [])]

    unresolved, ambiguous, start = [], [], []
    for value in seed_values:
        node_id = resolve_seed(graph, value)
        if node_id is None:
            rivals = serve.find_node_ambiguity(graph, value)
            if rivals:
                ambiguous.append({
                    "seed": value,
                    "candidates": [node_record(graph, rival) for rival in rivals[:12]],
                })
            else:
                unresolved.append(value)
        elif node_id not in start:
            start.append(node_id)

    terms = []
    if not start and question:
        terms = serve._query_terms(question)
        scores = serve._score_query(graph, terms, collect_per_term_seeds=True)
        start = serve._pick_seeds(
            scores.ranked, G=graph,
            best_seed_by_term=scores.best_seed_by_term,
            term_order=scores.term_order,
        )

    payload = {
        "schema": SCHEMA,
        "graphify": {
            "version": found,
            "supported_versions": list(req.get("supported_versions") or []),
        },
        "graph": {
            "path": str(graph_path),
            "format": graph_format,
            "node_count": graph.number_of_nodes(),
            "edge_count": graph.number_of_edges(),
            "directed": graph.is_directed(),
        },
        "query": {
            "question": question,
            "terms": terms,
            "seeds": seed_values,
            "mode": mode,
            "depth": depth,
        },
        "unresolved_seeds": unresolved,
        "ambiguous_seeds": ambiguous,
        "truncated": False,
    }

    if not start:
        if ambiguous:
            payload.update({
                "status": "ambiguous",
                "message": "seed symbol is defined in several indexed files; "
                           "cite one file explicitly",
                "seeds": [],
                "nodes": [],
                "edges": [],
                "counts": {"nodes": 0, "edges": 0},
            })
        elif unresolved:
            payload.update({
                "status": "no_match",
                "message": "no unique node matched seed(s): %s" % ", ".join(unresolved),
                "seeds": [],
                "nodes": [],
                "edges": [],
                "counts": {"nodes": 0, "edges": 0},
            })
        else:
            payload.update({
                "status": "no_match",
                "message": "no matching nodes found for the question",
                "seeds": [],
                "nodes": [],
                "edges": [],
                "counts": {"nodes": 0, "edges": 0},
            })
        emit(payload)
        return

    view = serve._traversal_view(graph)
    if mode == "dfs":
        nodes, edge_pairs = serve._dfs(view, start, depth)
    else:
        nodes, edge_pairs = serve._bfs(view, start, depth)

    seed_set = set(start)
    ordered = [n for n in start if n in nodes]
    ordered += sorted(n for n in nodes if n not in seed_set)
    truncated = False
    if len(ordered) > req["max_nodes"]:
        ordered = ordered[: req["max_nodes"]]
        truncated = True
    included = set(ordered)

    records = []
    for u, v in edge_pairs:
        if u not in included or v not in included:
            continue
        records.extend(edge_records(view, u, v))
    records.sort(key=lambda r: (
        r["source"], r["target"], r["relation"],
        r.get("source_file") or "", r.get("source_location") or "",
    ))
    if len(records) > req["max_edges"]:
        records = records[: req["max_edges"]]
        truncated = True

    payload.update({
        "status": "ok",
        "message": None,
        "seeds": [node_record(graph, n, seed=True) for n in start],
        "nodes": [node_record(graph, n, n in seed_set) for n in ordered],
        "edges": records,
        "truncated": truncated,
        "counts": {"nodes": len(ordered), "edges": len(records)},
    })
    emit(payload)


try:
    main()
except SystemExit:
    raise
except Exception as exc:
    fail("error", "unexpected graphify query failure: %s: %s"
         % (type(exc).__name__, exc))
'''
