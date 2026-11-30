"""claude-mem, the read-only memory backend (Stage 5, Task 3c).

User decision 2026-11-07: claude-mem (thedotmack, Apache License 2.0,
installed at 15.11.1) replaces Basic Memory as the persistent cross-session
memory. It captures and summarizes on its own — its hooks, its observer on
the user's own key, its local store — so this module never writes anything
and adds no summarizer. What the harness does is READ, controller-side only:

- :class:`ClaudeMemAdapter` speaks the maintenance bridge's adapter surface
  (``search`` / ``read`` / ``write``) over loopback HTTP to the local worker
  service, with stdlib ``urllib`` only. The port is found with the plugin's
  own rule (environment ``CLAUDE_MEM_WORKER_PORT``, then that key in
  ``~/.claude-mem/settings.json`` — read ONLY that key — then the per-UID
  default ``37700 + (uid % 100)``; all three verified from the installed
  plugin's source, never hard-coded for this host). Loopback only: any other
  host is refused.
- :func:`claude_mem_project` names a worktree the way claude-mem itself does
  (its path-source rule: the git checkout root's basename, and
  ``<parent repo>/<worktree>`` for a linked worktree), so two worktrees of
  one repository stay separate projects.
- :func:`claude_mem_refs` builds the reference block the state snapshot
  carries: where the memory lives and how to search it — references only,
  never content, never authority.

Responses are bounded (64 KiB, truncated with a flag), redacted through
:func:`context.redact_text`, and every result carries
``{"source": "claude-mem", "authority": "none"}``. Timeouts are short
(<= 3 s) and every failure answers ``{"status": "unavailable", ...}`` — the
adapter never raises into the bridge.
"""
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .context import redact_text

#: The plugin's own environment names (its Pi extension and skills).
PORT_ENV = "CLAUDE_MEM_WORKER_PORT"
HOST_ENV = "CLAUDE_MEM_WORKER_HOST"
DATA_DIR_ENV = "CLAUDE_MEM_DATA_DIR"
SETTINGS_DIR_NAME = ".claude-mem"
SETTINGS_FILE = "settings.json"
PORT_KEY = "CLAUDE_MEM_WORKER_PORT"

#: The plugin's documented default: ``37700 + (uid % 100)`` (its skills'
#: port rule and ``WORKER_PORT_BASE`` in request-groups.mjs; multi-account
#: setups override it through settings or the environment).
PORT_BASE = 37700
MIN_PORT, MAX_PORT = 1024, 65535

#: Loopback is the whole network surface: the worker binds it and the
#: controller refuses to point anywhere else (``CLAUDE_MEM_WORKER_HOST``
#: with a non-loopback value raises at construction, never silently dials).
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
DEFAULT_HOST = "127.0.0.1"

#: The worker clamps search limits to 1..20 itself (worker-service
#: handleSemanticContext); the adapter asks for the same bound.
SEARCH_LIMIT_MAX = 20
#: One response body is read to at most this many bytes; a cut body is
#: reported with ``truncated`` (the bridge's own 64 KiB protocol bound
#: matches).
RESPONSE_LIMIT_BYTES = 64 * 1024
#: Every string field inside a result is capped, so a parsed payload stays
#: well under the protocol bound too.
TEXT_FIELD_LIMIT = 8192
HEALTH_TIMEOUT_SECONDS = 1.5
REQUEST_TIMEOUT_SECONDS = 3.0
#: Health answers are cached per base URL for this many seconds: queue and
#: profile construction both probe, and an unreachable worker must not cost
#: a full timeout each time.
HEALTH_CACHE_TTL = 10.0

#: The complete set of requests this module may ever issue (asserted by
#: tests; ``write`` issues none at all).
ALLOWED_REQUESTS = frozenset({("GET", "/api/health"),
                              ("GET", "/api/search"),
                              ("POST", "/api/observations/batch")})

#: The how-to-search line every memory reference carries.
HOW_TO_SEARCH = "claude-mem mem-search skill / MCP search tools"

#: ``write`` is refused without a single byte leaving the controller.
UNSUPPORTED_REASON = ("memory is captured by claude-mem itself; "
                      "the harness writes none")

#: claude-mem's fallback name for a path with no usable basename.
UNKNOWN_PROJECT = "unknown-project"

#: claude-mem's project-root markers (its findMarkerProjectRoot walk).
PROJECT_ROOT_MARKERS = (".claude-mem-project", ".claude-mem.json")
MARKER_WALK_DEPTH = 64

_GITDIR_RE = re.compile(r"^gitdir:\s*(.+)$", re.S)
_WORKTREES_RE = re.compile(r"^(.+)[/\\]\.git[/\\]worktrees[/\\]([^/\\]+)$", re.S)
_MODULES_RE = re.compile(r"^(.+)[/\\]\.git[/\\]modules[/\\](.+)$", re.S)
_BARE_WORKTREES_RE = re.compile(r"^(.+)[/\\]worktrees[/\\]([^/\\]+)$", re.S)


# -- the port rule -----------------------------------------------------------

def default_worker_port(uid=None):
    """The plugin's per-UID default port: ``37700 + (uid % 100)``."""
    uid = os.getuid() if uid is None else uid
    return PORT_BASE + (uid % 100 + 100) % 100


def _valid_port(value):
    """The port `value` names when it is a whole port in 1024..65535, else
    None (an invalid source is skipped, the next source in the rule wins)."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if MIN_PORT <= port <= MAX_PORT else None


def _settings_port(data_dir):
    """The port key of claude-mem's settings.json — that key ONLY — or None.
    Both shapes the plugin's own reader accepts count: a flat mapping and
    the nested ``{"env": {...}}`` form used by managed settings."""
    try:
        document = json.loads(
            (Path(data_dir) / SETTINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    holders = [document]
    nested = document.get("env")
    if isinstance(nested, dict) and any(isinstance(name, str)
                                         and name.startswith("CLAUDE_MEM_")
                                         for name in nested):
        holders.insert(0, nested)
    for holder in holders:
        port = _valid_port(holder.get(PORT_KEY))
        if port is not None:
            return port
    return None


def resolve_worker_port(env=None):
    """The worker port by claude-mem's own rule: the ``CLAUDE_MEM_WORKER_PORT``
    environment value, then the same key in ``<data dir>/settings.json``
    (``CLAUDE_MEM_DATA_DIR`` or ``~/.claude-mem``; the key only), then the
    per-UID default. The first VALID value wins; invalid values fall
    through to the next source."""
    env = os.environ if env is None else env
    port = _valid_port(env.get(PORT_ENV))
    if port is not None:
        return port
    data_dir = env.get(DATA_DIR_ENV)
    if not data_dir:
        home = env.get("HOME") or os.path.expanduser("~")
        data_dir = str(Path(home) / SETTINGS_DIR_NAME)
    port = _settings_port(data_dir)
    if port is not None:
        return port
    return default_worker_port()


def _loopback_host(host):
    """The loopback address a configured host names (``localhost`` →
    127.0.0.1), or ValueError naming the host: claude-mem's own remote-worker
    setting must never send a harness request off the machine, so anything
    that is not loopback is refused before any connection is built."""
    host = (host or "").strip()
    if host == "localhost":
        return DEFAULT_HOST
    if host in LOOPBACK_HOSTS:
        return host
    raise ValueError(f"claude-mem worker host is not loopback: {host or '(empty)'}")


def default_base_url(env=None):
    """The worker base URL the environment names — the ONE place every
    default URL is built (health, search, read): ``CLAUDE_MEM_WORKER_HOST``
    (loopback only, refused otherwise) on the port :func:`resolve_worker_port`
    finds. Raises ValueError for a non-loopback host; callers that cannot
    raise answer it as an unavailable backend instead."""
    env = os.environ if env is None else env
    host = _loopback_host(env.get(HOST_ENV) or DEFAULT_HOST)
    netloc = f"[{host}]:{resolve_worker_port(env)}" if ":" in host \
        else f"{host}:{resolve_worker_port(env)}"
    return f"http://{netloc}"


# -- project naming ----------------------------------------------------------

def _git_checkout_root(path):
    """The nearest ancestor of `path` that carries a ``.git`` (directory or
    linked-worktree file) — claude-mem's findGitRepoRoot, measured from the
    filesystem instead of spawning git."""
    current = Path(path)
    while True:
        if (current / ".git").exists():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _marker_root(path):
    """The nearest ancestor directory carrying one of claude-mem's project
    markers, walking at most MARKER_WALK_DEPTH levels and stopping at the
    home, the temp root or the host config dir (its findMarkerProjectRoot)."""
    stops = set()
    for raw in (os.path.expanduser("~"), tempfile.gettempdir(),
                os.environ.get("CLAUDE_CONFIG_DIR")):
        if not raw:
            continue
        resolved = Path(raw)
        stops.add(str(resolved))
        stops.add(str(Path(os.path.realpath(resolved))))
    current = Path(path).resolve()
    for _ in range(MARKER_WALK_DEPTH):
        if str(current) in stops:
            return None
        if any((current / marker).exists() for marker in PROJECT_ROOT_MARKERS):
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return None


def _linked_identity(checkout):
    """``(parent_project_name, leaf_name)`` when `checkout` is a linked git
    worktree or a submodule — claude-mem's detectWorktree — else None.

    The leaf is the checkout's own basename (what ``git rev-parse
    --show-toplevel`` reports there); the parent name is the parent
    checkout's basename (``<parent>/.git/worktrees/<name>``), the bare
    repository's name (``<parent>/worktrees/<name>`` plus a commondir file),
    or the submodule's relative path under its parent."""
    git_file = checkout / ".git"
    try:
        if not git_file.is_file():
            return None
        content = git_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    match = _GITDIR_RE.match(content)
    if not match:
        return None
    gitdir = Path(match.group(1).strip())
    if not gitdir.is_absolute():
        gitdir = checkout / gitdir
    leaf = checkout.name or UNKNOWN_PROJECT
    worktrees = _WORKTREES_RE.match(str(gitdir))
    if worktrees:
        parent = Path(worktrees.group(1)).name or UNKNOWN_PROJECT
        return parent, leaf
    modules = _MODULES_RE.match(str(gitdir))
    if modules:
        parent = Path(modules.group(1)).name or UNKNOWN_PROJECT
        relative = modules.group(2).replace("\\", "/").strip("/")
        submodule_leaf = relative.split("/")[-1] if relative else None
        return parent, (submodule_leaf or leaf)
    bare = _BARE_WORKTREES_RE.match(str(gitdir))
    if bare and (gitdir / "commondir").exists():
        parent = Path(bare.group(1)).name
        parent = parent[:-len(".git")] if parent.endswith(".git") else parent
        if not parent or parent.startswith("."):
            parent = Path(bare.group(1)).parent.name or UNKNOWN_PROJECT
        return parent, leaf
    return None


def claude_mem_project(worktree):
    """The claude-mem project name for one worktree, by claude-mem's own
    path-source rule: the git checkout root's basename, and for a linked
    worktree ``<parent repo>/<worktree leaf>`` (so two worktrees of one
    repository stay separate projects), falling back to a project-marker
    root and then the path itself. Never raises."""
    try:
        path = Path(str(worktree)).expanduser()
        checkout = _git_checkout_root(path)
        if checkout is None:
            checkout = _marker_root(path) or path
        name = checkout.name or UNKNOWN_PROJECT
        identity = _linked_identity(checkout)
        if identity is not None:
            parent, leaf = identity
            return parent if leaf == parent else f"{parent}/{leaf}"
        return name
    except (OSError, ValueError, RuntimeError):
        try:
            return Path(str(worktree)).name or UNKNOWN_PROJECT
        except (OSError, ValueError):  # pragma: no cover - basename never fails
            return UNKNOWN_PROJECT


# -- bounded, redacted payloads ----------------------------------------------

def _bounded(text):
    return text if len(text) <= TEXT_FIELD_LIMIT \
        else text[:TEXT_FIELD_LIMIT - 1] + "\u2026"


def _sanitize(value):
    """`value` with every string redacted (credential assignments) and
    capped; nested containers walked. claude-mem content is untrusted text
    — it is never authority, and it never carries a credential onward."""
    if isinstance(value, dict):
        return {key: _sanitize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _bounded(redact_text(value))
    return value


def _tagged(record):
    sanitized = _sanitize(record) if isinstance(record, dict) else {"value": record}
    sanitized["source"] = "claude-mem"
    sanitized["authority"] = "none"
    return sanitized


def _unavailable(reason):
    return {"status": "unavailable", "reason": _bounded(str(reason))}


# -- health ------------------------------------------------------------------

_health_cache = {}


def worker_health(base_url=None, *, timeout=HEALTH_TIMEOUT_SECONDS):
    """``{"status": "ok", "version": ...}`` from ``GET /api/health`` (the
    one liveness read), or ``{"status": "unavailable", "reason": ...}``.
    Never raises; cached per base URL for HEALTH_CACHE_TTL seconds so the
    several controller-side consults in one process do not re-probe. A
    non-loopback configured host is refused with the reason and no
    connection is attempted."""
    if base_url is None:
        try:
            base_url = default_base_url()
        except ValueError as exc:
            return _unavailable(exc)
    now = time.monotonic()
    cached = _health_cache.get(base_url)
    if cached and now - cached[0] < HEALTH_CACHE_TTL:
        return dict(cached[1])
    result = _request_json(base_url, "GET", "/api/health", timeout=timeout)
    if result[0] is not None and isinstance(result[0], dict) \
            and result[0].get("status") in ("ok", "healthy"):
        answer = {"status": "ok",
                  "version": result[0].get("version")
                  if isinstance(result[0].get("version"), str) else None}
    else:
        reason = result[2] if result[2] is not None else "the worker did not answer health"
        answer = _unavailable(reason)
    _health_cache[base_url] = (now, dict(answer))
    return answer


def _request_json(base_url, method, path, *, body=None,
                  timeout=REQUEST_TIMEOUT_SECONDS):
    """One allowlisted HTTP request. Returns ``(document, truncated, error)``
    — exactly one of document/error set; ``truncated`` flags a body cut at
    RESPONSE_LIMIT_BYTES. Raises nothing: transport and decode failures come
    back as the error string. Proxies are bypassed outright (a direct
    loopback connection, never the system proxy)."""
    if (method, path.split("?", 1)[0]) not in ALLOWED_REQUESTS:
        return None, False, f"{method} {path.split('?', 1)[0]} is not an allowed claude-mem request"
    url = base_url + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("content-type", "application/json")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        """A 3xx is an answer, never an instruction: following a redirect
        could send the request anywhere, so none is followed."""

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(RESPONSE_LIMIT_BYTES + 1)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        return None, False, f"{type(exc).__name__}: {exc}"
    truncated = len(raw) > RESPONSE_LIMIT_BYTES
    if truncated:
        raw = raw[:RESPONSE_LIMIT_BYTES]
    try:
        return json.loads(raw.decode("utf-8", errors="strict")), truncated, None
    except (ValueError, UnicodeError):
        return None, truncated, "the response body was not JSON"


# -- the adapter -------------------------------------------------------------

class ClaudeMemAdapter:
    """The maintenance bridge's memory adapter over the local claude-mem
    worker (loopback HTTP, stdlib urllib only).

    ``search`` scopes ``GET /api/search`` to the project the CONTROLLER
    bound from the task (the bridge refuses a model-supplied project);
    ``read`` fetches one observation through ``POST /api/observations/batch``
    (the plugin's own get-observations step); ``write`` is unsupported —
    claude-mem captures memory itself and the harness writes none, so no
    request is ever sent. Every response is bounded and redacted, every
    result is tagged ``{"source": "claude-mem", "authority": "none"}``, and
    every failure answers ``{"status": "unavailable", ...}`` instead of
    raising into the bridge."""

    available = True
    name = "claude-mem"

    def __init__(self, cfg=None, *, base_url=None, env=None):
        self.cfg = cfg
        self._env = env
        self.base_url = base_url if base_url else self._default_base_url()
        self.base_url = self._loopback(self.base_url)

    @staticmethod
    def _loopback(base_url):
        """`base_url` after refusing anything but loopback: the worker is a
        local service, so a non-loopback host is a misconfiguration the
        controller refuses to dial (ValueError, never a silent request)."""
        parts = urllib.parse.urlsplit(base_url)
        try:
            host = _loopback_host(parts.hostname or "")
        except ValueError:
            raise ValueError(f"claude-mem is loopback-only; refusing {base_url!r}") \
                from None
        if parts.scheme != "http" or parts.port is None:
            raise ValueError(f"claude-mem is loopback-only; refusing {base_url!r}")
        netloc = f"[{host}]:{parts.port}" if ":" in host else f"{host}:{parts.port}"
        return urllib.parse.urlunsplit(("http", netloc, parts.path, "", ""))

    def _default_base_url(self):
        return default_base_url(self._env if self._env is not None else os.environ)

    # -- the adapter surface ------------------------------------------------

    def health(self):
        return worker_health(self.base_url)

    def search(self, project, query, limit):
        try:
            bounded = max(1, min(SEARCH_LIMIT_MAX, int(limit)))
        except (TypeError, ValueError):
            bounded = SEARCH_LIMIT_MAX
        params = urllib.parse.urlencode({"query": str(query), "limit": bounded,
                                         "project": str(project)})
        document, truncated, error = _request_json(
            self.base_url, "GET", "/api/search?" + params)
        if error is not None:
            if truncated:
                return self._oversized(error)
            return _unavailable(error)
        observations = document.get("observations") if isinstance(document, dict) else None
        if not isinstance(observations, list):
            # claude-mem answers a matchless search with a {"content": ...}
            # text object and no observations key (its zero-result shape,
            # worker-service's orchestrator): a completed, EMPTY search.
            if isinstance(document, dict) and isinstance(document.get("content"), list):
                observations = []
            else:
                return _unavailable("the search response named no observations")
        return {"status": "ok", "truncated": truncated,
                "results": [_tagged(item) for item in observations]}

    def read(self, project, note_id):
        ident = str(note_id)
        if ident.isdigit():
            ident = int(ident)
        document, truncated, error = _request_json(
            self.base_url, "POST", "/api/observations/batch", body={"ids": [ident]})
        if error is not None:
            if truncated:
                # The Task 3c review carry-over: an oversized read answers in
                # the read shape — a truncated, tagged NOTE — never the
                # search-shaped ``results`` list.
                return self._oversized_read(error)
            return _unavailable(error)
        if not isinstance(document, list):
            return _unavailable("the observations response was not a list")
        if not document:
            return {"status": "missing", "reason": "no observation with that id"}
        return {"status": "ok", "truncated": truncated, "note": _tagged(document[0])}

    def write(self, project, note, expected_revision):
        """Refused without a single request: claude-mem captures memory on
        its own; the harness never writes it."""
        return {"status": "unsupported", "reason": UNSUPPORTED_REASON}

    @staticmethod
    def _oversized(error):
        """The bounded answer when the response body itself was cut at the
        byte limit: no content crosses, the flag says so."""
        return {"status": "ok", "truncated": True,
                "results": [{"source": "claude-mem", "authority": "none",
                             "content": _bounded(redact_text(
                                 f"claude-mem response exceeded {RESPONSE_LIMIT_BYTES} "
                                 f"bytes and was truncated ({error})"))}]}

    @staticmethod
    def _oversized_read(error):
        """The same bounded refusal in the READ shape: one truncated, tagged
        note body — a caller reading one observation never meets a search-
        shaped ``results`` list."""
        return {"status": "ok", "truncated": True,
                "note": {"source": "claude-mem", "authority": "none",
                         "content": _bounded(redact_text(
                             f"claude-mem response exceeded {RESPONSE_LIMIT_BYTES} "
                             f"bytes and was truncated ({error})"))}}


# -- the snapshot's reference block ------------------------------------------

def claude_mem_refs(worktree):
    """The state snapshot's memory reference block for one worktree:
    backend, health status and version, the claude-mem project name and how
    to search it. References only — no memory content, never authority."""
    project = claude_mem_project(worktree) if worktree else None
    health = worker_health()
    return {"backend": "claude-mem", "status": health.get("status", "unavailable"),
            "version": health.get("version"), "project": project,
            "how_to_search": HOW_TO_SEARCH}
