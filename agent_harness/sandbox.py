"""The write boundary: a process tree may write only inside its job's roots.

macOS Seatbelt (`sandbox-exec`) confines writes; reads and the whole network stay
open. Codex runs under its own permission profile instead, because Seatbelt does
not nest under a restrictive outer profile. docs/SANDBOX_NOTES.md records the
configurations verified on this machine and the ones that were rejected.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Variables of the session that launched us. A child must never reach the parent
# session's messaging socket or inherit its sandbox markers. ORCA_ also removes
# Orca's hook-routing variables (ORCA_AGENT_HOOK_*, ORCA_PANE_KEY) and its
# session spawn token, so a sandboxed process cannot ask the running Orca app
# to start terminals or agents outside the sandbox (AM-012).
HOST_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_", "CLAUDE_EFFORT", "CLAUDE_PID", "CODEX_SANDBOX", "PASEO_", "ORCA_")

#: The caller's PYTHONPATH as it was before a controller child injected the
#: checkout into it (AM-009). runner_env sets it (empty means the caller had no
#: PYTHONPATH) and child_env restores PYTHONPATH from it, so worker shells and
#: supervisors import the folder's code, never the controller's agent_harness.
PARENT_PYTHONPATH = "AGENT_MANAGER_PARENT_PYTHONPATH"

DEVICES = ('(literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") '
           '(literal "/dev/dtracehelper") (regex #"^/dev/fd/") (regex #"^/dev/ttys")')


class BoundaryError(ValueError):
    pass


class ProtectedRootError(BoundaryError):
    """A manifest root reaches a path no maintenance session may touch
    (BoundaryError's isolation rule): a DEPENDENCY needs a protected root,
    which is a setup fact — the controller holds the task with needs_setup
    naming the root (s5-pi-managed-install scope 3), never a launch failure."""


def child_env(extra=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith(HOST_PREFIXES)}
    # AM-009: a controller child runs with the checkout injected into
    # PYTHONPATH. Restore the caller's original value the launcher recorded in
    # the carrier — an empty carrier means it was unset, so the injected path
    # is removed — and never leak the carrier itself. Without a carrier,
    # PYTHONPATH is the caller's own genuine value and survives untouched.
    parent = env.pop(PARENT_PYTHONPATH, None)
    if parent is not None:
        if parent:
            env["PYTHONPATH"] = parent
        else:
            env.pop("PYTHONPATH", None)
    env.update(extra or {})
    return env


def runner_env(package_root):
    """The launch environment of a controller child: the detached worker
    runner (worker.py) or the headless watch runner (runner.py).

    PYTHONPATH points at this checkout so `python -m agent_harness` imports it,
    while the caller's own PYTHONPATH travels in PARENT_PYTHONPATH (empty means
    unset) for child_env to restore in the children it spawns (AM-009). A
    carrier that is already set survives untouched, so a runner launched from
    an injected runner — the watch runner starting worker calls — keeps the
    original caller value instead of redefining it as this checkout.
    """
    env = dict(os.environ)
    env.setdefault(PARENT_PYTHONPATH, os.environ.get("PYTHONPATH", ""))
    env["PYTHONPATH"] = str(package_root)
    return env


def _resolved(path):
    text = str(Path(path).resolve())
    # Paths are spliced into profiles and provider configs; anything that could
    # end a string is refused.
    if any(ch in text for ch in '"\\\n'):
        raise BoundaryError(f"Unsupported character in sandbox path: {text!r}")
    return text


def quote(path):
    return f'"{_resolved(path)}"'


def _quotable(text):
    """A double-quoted literal that keeps `text` EXACTLY as given — no
    realpath resolution — for paths dyld opens verbatim (otool spellings and
    their symlink hops); only the hostile-character check applies."""
    if any(ch in text for ch in '"\\\n'):
        raise BoundaryError(f"Unsupported character in sandbox path: {text!r}")
    return f'"{text}"'


REGEX_META = re.compile(r"[\\^$.|?*+()\[\]{}]")


def regex_quote(text):
    """Escape regex metacharacters so a path matches only itself; leaves
    ordinary characters (spaces included) literal for ICU regex."""
    return REGEX_META.sub(lambda match: "\\" + match.group(), text)


def host_private_paths():
    """Existing host folders a sandboxed child must not even read (AM-012).

    The Orca CLI authenticates to the running app through orca-runtime.json in
    its data folder and a Unix socket beside it, so every sandboxed process is
    denied reads there and connections to its sockets. The controller's own
    ORCA_USER_DATA_PATH (read before host variables are stripped from child
    environments) overrides the default location; ORCA_DEV_USER_DATA_PATH adds
    a development copy. Folders that do not exist add no rule, so machines
    without Orca get no deny rules at all.
    """
    candidates = [os.environ.get("ORCA_USER_DATA_PATH")
                  or Path.home() / "Library" / "Application Support" / "orca",
                  os.environ.get("ORCA_DEV_USER_DATA_PATH")]
    paths = []
    for candidate in candidates:
        if not candidate:
            continue
        resolved = Path(_resolved(Path(candidate).expanduser()))
        if resolved.is_dir() and resolved not in paths:
            paths.append(resolved)
    return paths


#: Which environment variable relocates each supervisor CLI's whole
#: configuration and credentials (A8). Orca runs hosted Codex agents with a
#: CODEX_HOME inside its private data folder and keeps its Claude profiles
#: under it as well; after A1 that folder is unreadable inside every sandbox,
#: so a supervisor inheriting such a value could not read its own settings and
#: would fail obscurely. The launch refuses instead, and doctor reports both
#: variables; nothing inside the folders is ever read.
SUPERVISOR_CONFIG_VARS = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR"}


def config_dir_conflict(provider, env, private_paths=None, cwd=None):
    """The (variable, config path, private path) triple when `provider`'s
    config-dir variable in `env` resolves inside a host-private folder, else
    None (A8).

    Only the chosen provider's variable is compared: a Codex launch checks
    CODEX_HOME alone, a Claude launch CLAUDE_CONFIG_DIR. Values are resolved
    first, so symlinks into the private folder are caught, and the comparison
    is equality or proper nesting, component by component — never a string
    prefix, which would also flag a sibling that merely shares a spelling.
    Unset or empty variables and missing host folders (`host_private_paths`
    returns only existing ones) mean no restriction.
    """
    variable = SUPERVISOR_CONFIG_VARS.get(provider)
    value = (env or {}).get(variable) if variable else None
    if not value:
        return None
    config = Path(value).expanduser()
    config = ((Path(cwd) / config) if cwd is not None else config).resolve()
    for private in (host_private_paths() if private_paths is None else private_paths):
        if config == private or private in config.parents:
            return variable, config, private
    return None


#: Pi agent-dir subtrees that hold configuration, credentials, installed
#: extension code, executables or globally loaded resources (AM-013).
#: Anything planted there loads or runs in the user's next unsandboxed Pi
#: session: extensions/, npm/ and git/ are Pi's package/install/history trees
#: (package-manager.js), bin/ holds tools Pi runs, and skills/, prompts/ and
#: themes/ are the global resource roots Pi's resource-loader.js discovers
#: (lines 757-759); mcp-oauth/ and mcp-oauth-encrypted/ are the adapter's
#: OAuth token stores (mcp-auth.ts).
PI_PROTECTED_DIRS = ("extensions", "npm", "git", "bin", "skills", "prompts", "themes",
                     "mcp-oauth", "mcp-oauth-encrypted")
#: Pi agent-dir files a worker must never write. Pi core reads settings.json
#: and auth.json/models.json/models-store.json (settings-manager.js,
#: agent-session-services.js), keybindings.json (keybindings.js) and the
#: SYSTEM.md/APPEND_SYSTEM.md global prompts (resource-loader.js); the
#: installed pi-mcp-adapter reads its mcp.json and mcp-adapter.json configs
#: (config.ts), the mcp-auth.json sign-ins and mcp-project-approvals.json
#: server-trust grants (project-server-trust.ts).
PI_PROTECTED_FILES = ("settings.json", "auth.json", "models-store.json", "models.json",
                      "keybindings.json", "SYSTEM.md", "APPEND_SYSTEM.md",
                      "mcp.json", "mcp-adapter.json", "mcp-auth.json", "mcp-project-approvals.json")


def pi_protected_paths(agent_dir=None):
    """(dirs, files) inside Pi's agent dir that stay read-only in a sandbox.

    The agent dir itself remains a writable root because installed Pi reads
    settings.json and auth.json from it and writes its measured caches there
    (mcp-cache.json and mcp-onboarding.json from pi-mcp-adapter, trust.json
    from trust decisions); see docs/SANDBOX_NOTES.md. The configuration,
    credentials, installed extension code, npm packages and binaries are
    denied after the roots, so a worker cannot change what the user's next
    unsandboxed Pi session loads or runs. A separate per-call agent dir was
    deferred because offline probes did not establish authenticated behavior.
    """
    agent = Path(agent_dir) if agent_dir is not None else Path.home() / ".pi" / "agent"
    return ([agent / name for name in PI_PROTECTED_DIRS],
            [agent / name for name in PI_PROTECTED_FILES])


def seatbelt_profile(roots, protected_dirs=(), protected_files=(), reopened=(), unreadable=()):
    """Allow writes under `roots` only; protected paths stay read-only inside them.

    Seatbelt applies the last matching rule. The deny after the roots re-protects
    Git hooks and config (anything planted there would later run outside any
    sandbox) and the harness runtime (job state and approvals), which lies inside
    the folder when the harness works on itself. `reopened` paths inside a
    protected one, such as the call's own scratch directory, are allowed last.
    `unreadable` host folders (AM-012: Orca's data) additionally deny reads and
    outbound connections to Unix sockets under them, so their runtime state and
    auth tokens cannot be reached from inside the sandbox.
    """
    allowed = " ".join(f"(subpath {quote(root)})" for root in roots)
    denied = " ".join([*(f"(subpath {quote(d)})" for d in protected_dirs),
                       *(f"(literal {quote(f)})" for f in protected_files)])
    profile = ["(version 1)", "(allow default)", "(deny file-write*)",
               f"(allow file-write* {allowed} {DEVICES})"]
    if denied:
        profile.append(f"(deny file-write* {denied})")
    if reopened:
        profile.append("(allow file-write* " + " ".join(f"(subpath {quote(p)})" for p in reopened) + ")")
    if unreadable:
        unreadable = [_resolved(path) for path in unreadable]
        profile.append("(deny file-read* " + " ".join(f'(subpath "{path}")' for path in unreadable) + ")")
        sockets = " ".join(f'(remote unix-socket (path-regex #"^{regex_quote(path)}/"))' for path in unreadable)
        profile.append(f"(deny network-outbound {sockets})")
    return "\n".join(profile) + "\n"


class Boundary:
    """Where one job's sandboxed processes may write: its folder, its scratch
    directory and the paths the user approved. Git hooks and config, and every
    harness runtime, stay read-only even inside them."""

    def __init__(self, folder, scratch, grants=(), protected_dirs=(), protected_files=(), job=None,
                 scratch_root=None):
        self.folder, self.scratch = Path(folder), Path(scratch)
        self.grants = [Path(path) for path in grants]
        self.protected_dirs, self.protected_files = list(protected_dirs), list(protected_files)
        self.job, self.scratch_root = job, Path(scratch_root or scratch)

    @property
    def roots(self):
        return [self.folder, self.scratch, *self.grants]

    def seatbelt(self):
        return seatbelt_profile(self.roots, self.protected_dirs, self.protected_files, reopened=[self.scratch],
                                unreadable=host_private_paths())

    def codex_filesystem(self):
        """The same boundary as a Codex permission profile. A more specific path
        wins, so .git can be writable while its hooks and config are not; the
        private host folders get "none", the no-access value Codex 0.164.0
        accepts (docs/SANDBOX_NOTES.md)."""
        entries = [('":root"', '"read"'),
                   ('":workspace_roots"', '{"."="write", ".git"="write", ".git/hooks"="read", ".git/config"="read"}')]
        entries += [(quote(path), '"write"') for path in (self.scratch, *self.grants)]
        entries += [(quote(path), '"read"') for path in (*self.protected_dirs, *self.protected_files)]
        entries += [(quote(path), '"none"') for path in host_private_paths()]
        return "{" + ", ".join(f"{key}={value}" for key, value in entries) + "}"

    def env(self):
        return child_env({"TMPDIR": f"{self.scratch}/", "CLAUDE_CODE_TMPDIR": str(self.scratch),
                          "GIT_CEILING_DIRECTORIES": str(self.scratch_root),
                          **({"AGENT_MANAGER_JOB": self.job} if self.job else {})})


def check_grant(path, runtime):
    """An extra writable path the user approved. Never a whole home, the system
    root, or the harness runtime, where job state and approvals live."""
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raise BoundaryError(f"Writable grant must be an absolute path: {path}")
    resolved = raw.resolve()
    runtime = Path(runtime).resolve()
    if resolved in (Path("/"), Path.home().resolve()) or len(resolved.parts) < 3:
        raise BoundaryError(f"Writable grant is too broad: {resolved}")
    if resolved == runtime or runtime in resolved.parents or resolved in runtime.parents:
        raise BoundaryError(f"Writable grant overlaps the harness runtime: {resolved}")
    return resolved


#: The maintenance sandbox (Stage 5 Task 3a): the restricted profile the
#: maintenance session (Pi or a helper, Task 3b) runs in. Unlike the worker
#: boundary above — writes confined, reads and network open — the maintenance
#: profile is closed by default for reads and network too; only what the
#: version-1 manifest declares is reachable. docs/SANDBOX_NOTES.md ("Maintenance
#: sandbox") records the reasoning and every fixed rule.
MAINTENANCE_COMPONENTS = ("pi", "helper")
MANIFEST_KEYS = ("version", "task_id", "project_id", "component", "read_roots", "write_roots",
                 "runtime_read_roots", "services")
MANIFEST_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{3,63}")

#: The fixed system read set every maintenance profile carries, so a program
#: can exec at all: the OS, system binaries and libraries, the dynamic linker
#: cache, timezone data and /etc (both spellings; realpath'd at build time),
#: and /private/var/select, whose /bin/sh trampolines through (outer-host
#: bisection 2026-11-07: without it sh dies "Error opening
#: /private/var/select/sh: Operation not permitted"). The ROOT directory
#: itself is allowed as a file-read* literal in the profile: dyld aborts every
#: child with SIGABRT unless it can read the root directory (same bisection);
#: a literal lists only the root's names, never contents below. Anything
#: beyond this set — an interpreter, helper binary or framework outside the
#: system set — is a runtime read root the controller declares explicitly.
MAINTENANCE_SYSTEM_READ_ROOTS = ("/System", "/usr/lib", "/usr/bin", "/usr/sbin", "/bin", "/sbin",
                                 "/private/var/db/dyld", "/private/var/db/timezone",
                                 "/private/var/select", "/private/etc", "/etc")
#: The root directory entry itself (readdir "/" only — names, not traversal).
MAINTENANCE_ROOT_LITERAL = '(literal "/")'
#: macOS reserves 104 bytes for a unix socket address path (sun_path); a
#: declared service path at or beyond the limit could never be bound or dialed.
UNIX_SOCKET_PATH_LIMIT = 104
#: Random devices a program may open besides DEVICES (which covers null, zero,
#: tty, dtracehelper, fd and ttys for reads and writes alike).
MAINTENANCE_RANDOM_DEVICES = '(literal "/dev/urandom") (literal "/dev/random")'

#: The only names maintenance_env ever copies from the provider environment.
#: HARNESS_ZAI_KEY is the fixed private child variable the existing worker
#: launch injects the Z.ai key under (jcode.JCODE_CHILD_KEY_ENV, launched from
#: worker.WorkerCalls.jcode_env); ZHIPU_API_KEY is the source variable name a
#: provider env file defines (jcode's default api_key_env); ZAI_API_KEY is
#: the variable Pi documents for the Z.ai Coding Plan (docs/providers.md) —
#: the maintenance controller reads ONLY the zai.key value from the user's
#: Pi auth.json and injects it there, so the sandboxed session authenticates
#: without ever reaching the real ~/.pi (Stage 5 Task 3b-2). Pi itself reads
#: no other credential from the environment. Everything else — CLAUDE*,
#: CODEX*, AGENT_MANAGER_*, SSH_AUTH_SOCK, GIT_*, cloud credentials — is
#: dropped because nothing outside this tuple is copied.
MAINTENANCE_PROVIDER_ENV_ALLOWLIST = ("HARNESS_ZAI_KEY", "ZHIPU_API_KEY", "ZAI_API_KEY")
MAINTENANCE_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
MAINTENANCE_LOCALE = "en_US.UTF-8"
MAINTENANCE_PROBE_TIMEOUT = 30


def _manifest_path(value, label):
    """One manifest path, validated: absolute, no '..' component, equal to
    its own realpath (a symlink anywhere in a declared path is an error, so a
    symlink can never widen the boundary), and never '/', the home directory
    or a path with fewer than three components (check_grant's breadth rules)."""
    if not isinstance(value, str) or not value:
        raise BoundaryError(f"{label} must be a non-empty string, not {value!r}")
    candidate = Path(value)
    if not candidate.is_absolute():
        raise BoundaryError(f"{label} must be an absolute path: {value}")
    if ".." in candidate.parts:
        raise BoundaryError(f"{label} must not contain a '..' component: {value}")
    resolved = _resolved(candidate)
    if resolved != str(candidate):
        raise BoundaryError(f"{label} must equal its own realpath (symlinked paths cannot "
                            f"widen the boundary): {value} -> {resolved}")
    if resolved == "/" or resolved == str(Path.home().resolve()) or len(Path(resolved).parts) < 3:
        raise BoundaryError(f"{label} is too broad: {resolved}")
    return resolved


def _overlaps(path, other):
    """True when `path` equals, contains or lies inside `other`."""
    path, other = Path(path), Path(other)
    return path == other or path in other.parents or other in path.parents


def _release_slice_of(root, pi_release_root, protected_path):
    """Whether `root` is the resolved current Pi release slice OF the
    protected path: `root` equals or lies inside the resolver's realpath'd
    `pi_release_root`, and that release itself sits inside the protected
    path's managed-releases subtree (<home>/agent/install/releases) — the
    self-managed layout's one admissible slice (s5-pi-managed-install)."""
    root, release = Path(root), Path(pi_release_root)
    if not (root == release or release in root.parents):
        return False
    releases = Path(protected_path) / "agent" / "install" / "releases"
    return release == releases or releases in release.parents


def _normalize_services(services):
    """Every declared connection: a unix socket by exact path or a tcp port.
    Seatbelt cannot filter host names, so tcp is port-scoped by necessity."""
    if not isinstance(services, list):
        raise BoundaryError(f"services must be a list, not {type(services).__name__}")
    normalized = []
    for service in services:
        if not isinstance(service, dict):
            raise BoundaryError(f"each service must be a dict, not {type(service).__name__}")
        kind = service.get("kind")
        if kind == "unix":
            if set(service) != {"kind", "path"}:
                raise BoundaryError(f'a unix service is exactly {"kind", "path"}, not {sorted(service)}')
            path = _manifest_path(service["path"], "unix service path")
            if len(path.encode("utf-8")) >= UNIX_SOCKET_PATH_LIMIT:
                raise BoundaryError(f"a unix service path must stay under the {UNIX_SOCKET_PATH_LIMIT}-byte "
                                    f"sun_path limit ({len(path.encode('utf-8'))} bytes): {path}")
            normalized.append({"kind": "unix", "path": path})
        elif kind == "tcp":
            if set(service) != {"kind", "port"}:
                raise BoundaryError(f'a tcp service is exactly {"kind", "port"}, not {sorted(service)}')
            port = service["port"]
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise BoundaryError(f"a tcp service port is an integer 1-65535, not {port!r}")
            normalized.append({"kind": "tcp", "port": port})
        else:
            raise BoundaryError(f'each service kind is "unix" or "tcp", not {kind!r}')
    unique = {json.dumps(service, sort_keys=True): service for service in normalized}
    return [unique[key] for key in sorted(unique)]


def _normalize_manifest(manifest, *, runtime=None, protected=(), maintenance_storage=None,
                        pi_release_root=None):
    """The structurally validated, normalized manifest (or BoundaryError):
    exactly MANIFEST_KEYS, version 1, ids matching MANIFEST_ID_RE, a known
    component, deduplicated and sorted root lists, normalized services. With
    `runtime` the isolation rules are enforced on top: write roots stay away
    from the runtime and every protected path — except that a write root
    inside the controller-declared `maintenance_storage` subdirectory of the
    runtime (the queue's per-project pi-memory store, Stage 5 Task 3b-2) is
    the one tolerated write, read roots may reach the runtime only through
    paths the caller lists in runtime_read_roots, and read or write roots
    never reach a protected path (another project, the source checkout). A
    runtime read root may overlap a protected path only as a slice of the
    harness runtime itself (self-hosting) or of the resolved current Pi
    release under a protected ~/.pi (pi_release_root); any other protected
    overlap is refused."""
    if not isinstance(manifest, dict):
        raise BoundaryError(f"the maintenance manifest must be a dict, not {type(manifest).__name__}")
    present = set(manifest)
    if present - set(MANIFEST_KEYS):
        raise BoundaryError(f"unknown maintenance manifest keys: {sorted(present - set(MANIFEST_KEYS))}")
    if set(MANIFEST_KEYS) - present:
        raise BoundaryError(f"missing maintenance manifest keys: {sorted(set(MANIFEST_KEYS) - present)}")
    version = manifest["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise BoundaryError(f"the maintenance manifest version must be 1, not {version!r}")
    for key in ("task_id", "project_id"):
        value = manifest[key]
        if not isinstance(value, str) or not MANIFEST_ID_RE.fullmatch(value):
            raise BoundaryError(f"{key} must match {MANIFEST_ID_RE.pattern}, not {value!r}")
    if manifest["component"] not in MAINTENANCE_COMPONENTS:
        raise BoundaryError(f"component must be one of {MAINTENANCE_COMPONENTS}, "
                            f"not {manifest['component']!r}")
    roots = {}
    for key in ("read_roots", "write_roots", "runtime_read_roots"):
        value = manifest[key]
        if not isinstance(value, list):
            raise BoundaryError(f"{key} must be a list of absolute paths, not {type(value).__name__}")
        if not value and key != "runtime_read_roots":
            raise BoundaryError(f"{key} must not be empty")
        roots[key] = sorted({_manifest_path(path, key) for path in value})
    normalized = {"version": 1, "task_id": manifest["task_id"], "project_id": manifest["project_id"],
                  "component": manifest["component"], **roots,
                  "services": _normalize_services(manifest["services"])}
    if runtime is not None:
        _check_manifest_isolation(normalized, runtime, protected, maintenance_storage,
                                  pi_release_root)
    return normalized


def _maintenance_storage_root(runtime, maintenance_storage):
    """The validated maintenance-storage directory: an absolute path that is
    a PROPER subdirectory of the runtime (never the runtime itself, its
    parent or an unrelated directory), by every manifest root rule. This is
    the one write excuse inside the runtime — the queue's per-project
    pi-memory stores live there (Stage 5 Task 3b-2), and the controller
    database, calls and bundles stay unwritable."""
    if maintenance_storage is None:
        return None
    storage = _manifest_path(str(maintenance_storage), "maintenance storage")
    runtime_real = _resolved(Path(runtime).expanduser())
    if storage == runtime_real or Path(runtime_real) not in Path(storage).parents:
        raise BoundaryError(f"maintenance storage must be a proper subdirectory of the harness "
                            f"runtime: {storage} vs {runtime_real}")
    return storage


def _check_manifest_isolation(normalized, runtime, protected, maintenance_storage=None,
                              pi_release_root=None):
    runtime = _resolved(Path(runtime).expanduser())
    storage = _maintenance_storage_root(runtime, maintenance_storage)
    protected_paths = [_resolved(Path(path).expanduser()) for path in protected]
    excused = set(normalized["runtime_read_roots"])
    for root in normalized["read_roots"]:
        if _overlaps(root, runtime) and root not in excused:
            raise BoundaryError(f"read root reaches the harness runtime without being listed in "
                                f"runtime_read_roots: {root}")
        for path in protected_paths:
            if _overlaps(root, path):
                raise BoundaryError(f"read root reaches a protected path: {root} vs {path}")
    for root in normalized["write_roots"]:
        if _overlaps(root, runtime) and not (storage is not None and
                                             Path(storage) in Path(root).parents):
            raise BoundaryError(f"write root equals, contains or lies inside the harness runtime "
                                f"(only a project store strictly inside the maintenance storage "
                                f"is writable): {root}")
        for path in protected_paths:
            if _overlaps(root, path):
                raise BoundaryError(f"write root equals, contains or lies inside a protected "
                                    f"path: {root} vs {path}")
        if not any(root == read or Path(read) in Path(root).parents for read in normalized["read_roots"]):
            raise BoundaryError(f"write root must lie inside a read root: {root}")
    for root in normalized["runtime_read_roots"]:
        if root == runtime or Path(root) in Path(runtime).parents:
            raise BoundaryError(f"runtime read root would re-open the whole harness runtime: {root}")
        for path in protected_paths:
            # A runtime read root may reach into a protected path in exactly
            # two cases: when it is a slice of the harness runtime itself —
            # the self-hosting case where the runtime sits inside the
            # protected source checkout — and when it is the resolved
            # CURRENT RELEASE of a self-managed Pi install living under that
            # protected path (~/.pi/agent/install/releases/<v>: Pi's own
            # code, s5-pi-managed-install). The release slice alone is
            # excused, and only when the controller passes the resolver's
            # realpath'd release directory: the launcher bin, current-version,
            # every other release and every secret beside them stay closed.
            inside_runtime = Path(runtime) in Path(root).parents
            release_slice = _release_slice_of(root, pi_release_root, path) \
                if pi_release_root is not None else False
            if _overlaps(root, path) and not inside_runtime and not release_slice:
                raise ProtectedRootError(f"runtime read root reaches a protected path (only paths "
                                         f"inside the harness runtime or the resolved Pi release "
                                         f"are excused): {root} vs {path}")


def validate_maintenance_manifest(manifest, *, runtime, protected=(), maintenance_storage=None,
                                 pi_release_root=None):
    """The normalized version-1 maintenance manifest, or BoundaryError.

    The controller validates and records the manifest (and its digest) before
    dispatch; the worker can neither supply nor modify it. `runtime` is the
    harness runtime holding the controller database; `protected` are paths no
    maintenance session may reach (the source checkout, other projects'
    roots); `maintenance_storage` optionally names a proper subdirectory of
    the runtime whose per-project stores (the queue's pi-memory store, Task
    3b-2) are the only writes tolerated inside it; `pi_release_root` is the
    resolver's realpath'd CURRENT Pi release directory — the one slice of a
    protected ~/.pi a self-managed install may contribute as a runtime read
    root (s5-pi-managed-install). See _normalize_manifest and
    _check_manifest_isolation for the exact rules, and
    docs/SANDBOX_NOTES.md for the profile they feed."""
    return _normalize_manifest(manifest, runtime=runtime, protected=protected,
                               maintenance_storage=maintenance_storage,
                               pi_release_root=pi_release_root)


def manifest_digest(manifest):
    """The sha256 of the canonical JSON of the normalized manifest: equal
    manifests (any root order) hash equally, so the controller can compare
    the dispatched manifest against the recorded one. Structural validation
    only — the same normalization validate_maintenance_manifest applies
    before its runtime checks, which never change the normalized value."""
    canonical = json.dumps(_normalize_manifest(manifest), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


OTOOL = "/usr/bin/otool"
#: Bound of the recursive library walk: a real interpreter graph is far below
#: this; hitting it means something loops (or a binary is hostile), and the
#: honest answer is a refusal, not a guess.
MAINTENANCE_LIBRARY_LIMIT = 200
#: Whole installation roots too broad to ever be one process's runtime root.
TOO_BROAD_INSTALL_ROOTS = ("/opt/homebrew", "/usr/local")


def _otool(*flags, path):
    try:
        result = subprocess.run([OTOOL, *flags, str(path)], capture_output=True, text=True,
                                timeout=MAINTENANCE_PROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BoundaryError(f"otool could not read {path}: {exc}") from exc
    if result.returncode != 0:
        raise BoundaryError(f"otool failed on {path}: {result.stderr.strip()[:200]}")
    return result.stdout


def _rpaths(path):
    """The LC_RPATH entries of `path`, in load-command order (otool -l)."""
    rpaths, pending = [], False
    for line in _otool("-l", path=path).splitlines():
        stripped = line.strip()
        if stripped == "cmd LC_RPATH":
            pending = True
        elif pending and stripped.startswith("path "):
            rpaths.append(stripped[len("path "):].split(" (offset")[0])
            pending = False
        elif stripped.startswith("cmd "):
            pending = False
    return rpaths


def _resolve_load_path(entry, executable_dir, loader_dir, rpaths, owner):
    """The absolute path dyld opens for one load-command entry, or
    BoundaryError naming it. @loader_path/@executable_path expand against
    the inspected file and the main executable — bare spellings (an
    LC_RPATH of just ``@loader_path``, as Homebrew's abseil ships for node)
    name the directory itself — and @rpath tries the inspected binary's
    LC_RPATH entries in order and takes the first existing file."""
    for variable, base in (("@executable_path", executable_dir), ("@loader_path", loader_dir)):
        if entry == variable:
            return str(base)
        if entry.startswith(variable + "/"):
            return str(Path(base) / entry[len(variable) + 1:])
    if entry.startswith("@rpath/"):
        rest = entry[len("@rpath/"):]
        for rpath in rpaths:
            expanded = _resolve_load_path(rpath, executable_dir, loader_dir, (), owner) \
                if rpath.startswith(("@executable_path", "@loader_path")) else rpath
            candidate = Path(expanded) / rest
            if candidate.exists():
                return str(candidate)
        raise BoundaryError(f"cannot resolve {entry} of {owner}: no LC_RPATH entry matches")
    if not entry.startswith("/"):
        raise BoundaryError(f"cannot resolve load path {entry!r} of {owner}: not absolute")
    return entry


def _is_system_path(path):
    return path == "/usr/lib" or path.startswith("/usr/lib/") or path == "/System" or path.startswith("/System/")


def _keg_or(path, fallback):
    """The Homebrew keg containing `path` (the ancestor two levels under
    Cellar, e.g. /opt/homebrew/Cellar/gettext/1.0 — Cellar/<name>/<version>),
    else `fallback`."""
    for ancestor in [path, *path.parents]:
        if ancestor.parent.parent.name == "Cellar":
            return ancestor
    return fallback


def _executable_libraries(executable):
    """(unresolved, resolved) for every non-system dylib `executable` loads,
    walked recursively from otool -L, bounded by MAINTENANCE_LIBRARY_LIMIT.
    `unresolved` is the exact spelling dyld opens (opt-symlink paths kept);
    `resolved` is its realpath. A missing tool or an unresolvable library is a
    BoundaryError naming it — never a guess."""
    real = Path(executable).expanduser()
    if not real.is_absolute():
        raise BoundaryError(f"the executable must be an absolute path: {executable}")
    real = real.resolve()
    if not real.is_file():
        raise BoundaryError(f"the executable does not exist: {executable}")
    executable_dir = str(real.parent)
    pairs, visited = [], {str(real)}
    pending = [str(real)]
    while pending:
        current = pending.pop(0)
        rpaths = _rpaths(current)
        lines = _otool("-L", path=current).splitlines()
        for line in lines[1:]:
            if not line.startswith("\t"):
                continue
            entry = line.strip().split(" (")[0]
            if not entry:
                continue
            opened = _resolve_load_path(entry, executable_dir, str(Path(current).parent), rpaths, current)
            resolved = Path(opened).resolve()
            # System libraries (shared-cache frameworks included — they have no
            # on-disk file) are covered by the fixed system read set.
            if _is_system_path(str(resolved)) or str(resolved) in visited:
                continue
            if not resolved.exists():
                raise BoundaryError(f"{entry} of {current} resolves to {resolved}, which does not exist")
            if len(visited) >= MAINTENANCE_LIBRARY_LIMIT:
                raise BoundaryError(f"the library graph of {executable} exceeds "
                                    f"{MAINTENANCE_LIBRARY_LIMIT} entries")
            visited.add(str(resolved))
            pairs.append((opened, str(resolved)))
            pending.append(str(resolved))
    return pairs


def _runtime_root(path, label):
    """One executable-runtime root, validated by the manifest's own rules."""
    root = _manifest_path(str(path), label)
    if root in TOO_BROAD_INSTALL_ROOTS:
        raise BoundaryError(f"{label} would be the whole installation root {root}; "
                            "refusing to widen the profile that far")
    return root


def executable_runtime_roots(executable):
    """The runtime read roots an executable needs: its own realpath'd install
    prefix (the Homebrew keg for a Cellar/framework layout, else the parent of
    its bin directory) plus, for every non-system dylib it loads (otool -L,
    recursive, bounded, @rpath/@loader_path/@executable_path resolved), the
    realpath of that library's keg or directory. Deterministic, deduplicated,
    sorted; every entry passes the manifest root rules and is never '/', the
    home directory, /usr/lib, /System or a whole /opt/homebrew|/usr/local.
    dyld needs each linked library readable — the first outer-host run
    aborted on /opt/homebrew/opt/gettext/lib/libintl.8.dylib (docs/
    SANDBOX_NOTES.md)."""
    real = Path(executable).expanduser().resolve()
    if not real.is_file():
        raise BoundaryError(f"the executable does not exist: {executable}")
    roots = {_runtime_root(_keg_or(real, real.parent.parent), "executable runtime root")}
    for opened, resolved in _executable_libraries(executable):
        library = Path(resolved)
        roots.add(_runtime_root(_keg_or(library, library.parent), "library runtime root"))
    # A root inside another root is redundant: the wider subpath already allows it.
    return sorted(root for root in roots
                  if not any(other != root and Path(other) in Path(root).parents for other in roots))


def executable_library_paths(executable):
    """The exact load paths dyld opens for those libraries — unresolved
    otool spellings (symlink hops like /opt/homebrew/opt/gettext/… kept),
    sorted and deduplicated; maintenance_profile turns each into a readable
    literal so the hops resolve under the profile."""
    paths = set()
    for opened, _ in _executable_libraries(executable):
        parts = Path(opened).parts
        if ".." not in parts:
            paths.add(opened)
            continue
        # @loader_path/../lib spellings (Homebrew node's brotli): the profile
        # refuses '..', so keep the walked prefix (its symlink hops still get
        # literals) and the canonical directory plus the file name dyld opens.
        prefix = Path(*parts[:parts.index("..")])
        paths.add(str(prefix))
        paths.add(str(Path(os.path.realpath(Path(opened).parent)) / Path(opened).name))
    return sorted(paths)


MAINTENANCE_ROOT_SYMLINKS = ("/etc", "/tmp", "/var")


def maintenance_profile(manifest, *, library_paths=()):
    """The read-isolated Seatbelt profile for a validated manifest.

    (allow default) with (deny file-read*), (deny file-write*) and (deny
    network*) re-allowed only by the manifest: reads under read_roots,
    runtime_read_roots and the fixed system set, writes under write_roots,
    outbound connections to declared services only, host_private_paths()
    unreadable even when a root contains them, exec/fork open so children
    inherit the profile. Three fixed additions the outer-host bisection of
    2026-11-07 forced: the root directory as a file-read* literal (dyld
    SIGABRTs every child without it); file-read-metadata on every ANCESTOR
    of every root and declared unix socket (a program that realpaths its own
    location walks them; metadata literals only, never a global allow); and,
    from `library_paths` (the unresolved otool spellings of the executable's
    linked dylibs, executable_library_paths), a file-read* literal for each
    load path and each symlink hop on it — dyld opens those exact spellings
    (e.g. /opt/homebrew/opt/gettext/lib/libintl.8.dylib through the
    /opt/homebrew/opt/gettext symlink), and only their realpaths sit inside
    the runtime read roots. Every library path must resolve inside a root,
    so the literals cannot widen reads beyond the declared libraries. The
    worker boundary stays byte-identical; see docs/SANDBOX_NOTES.md for why
    this shape was chosen. Structural validation only — the controller must
    have run validate_maintenance_manifest with runtime and protected first."""
    normalized = _normalize_manifest(manifest)
    sockets = [service["path"] for service in normalized["services"] if service["kind"] == "unix"]
    libraries = []
    for entry in library_paths:
        text = str(entry)
        candidate = Path(text)
        if not candidate.is_absolute() or ".." in candidate.parts:
            raise BoundaryError(f"a library path must be absolute without a '..' component: {text}")
        resolved = _resolved(candidate)
        reachable = (*normalized["read_roots"], *normalized["runtime_read_roots"])
        if not any(resolved == root or Path(root) in Path(resolved).parents for root in reachable):
            raise BoundaryError(f"a library path resolves outside every root: {text} -> {resolved}")
        libraries.append((candidate, resolved))
    hops = sorted({str(part) for candidate, _ in libraries
                   for part in [candidate, *candidate.parents] if part.is_symlink()})
    reads = " ".join([MAINTENANCE_ROOT_LITERAL,
                      *(f"(subpath {quote(root)})" for root in sorted(
                          {_resolved(root) for root in MAINTENANCE_SYSTEM_READ_ROOTS})),
                      *(f"(subpath {quote(root)})" for root in normalized["read_roots"]),
                      *(f"(subpath {quote(root)})" for root in normalized["runtime_read_roots"]),
                      *(f"(literal {quote(path)})" for path in sockets),
                      *(f"(literal {_quotable(str(candidate))})" for candidate, _ in libraries),
                      *(f"(literal {_quotable(hop)})" for hop in hops),
                      DEVICES, MAINTENANCE_RANDOM_DEVICES])
    ancestors = sorted({str(parent)
                        for root in (*normalized["read_roots"], *normalized["write_roots"],
                                     *normalized["runtime_read_roots"], *sockets,
                                     *(str(candidate) for candidate, _ in libraries))
                        for parent in Path(root).parents})
    # The macOS root symlinks themselves (metadata only, i.e. readlink/stat
    # of the link): libc dials DNS at /var/run/mDNSResponder, and without
    # the /var link's metadata getaddrinfo fails ENOTFOUND (host-measured
    # 2026-11-07); /etc and /tmp are walked the same way.
    ancestors = sorted(set(ancestors) | set(MAINTENANCE_ROOT_SYMLINKS))
    metadata = " ".join(f"(literal {_quotable(parent)})" for parent in ancestors)
    writes = " ".join([*(f"(subpath {quote(root)})" for root in normalized["write_roots"]),
                       DEVICES,
                       *(f"(literal {quote(path)})" for path in sockets)])
    profile = ["(version 1)", "(allow default)",
               "(deny file-read*)",
               f"(allow file-read* {reads})",
               f"(allow file-read-metadata {metadata})",
               "(deny file-write*)",
               f"(allow file-write* {writes})",
               "(deny network*)"]
    services = []
    for service in normalized["services"]:
        if service["kind"] == "unix":
            services.append(f'(remote unix-socket (path-regex #"^{regex_quote(service["path"])}$"))')
        else:
            services.append(f'(remote ip "*:{service["port"]}")')
    if services:
        profile.append("(allow network-outbound " + " ".join(services) + ")")
    unreadable = [_resolved(path) for path in host_private_paths()]
    if unreadable:
        profile.append("(deny file-read* " + " ".join(f"(subpath {quote(path)})" for path in unreadable) + ")")
        profile.append("(deny network-outbound " + " ".join(
            f'(remote unix-socket (path-regex #"^{regex_quote(path)}/"))' for path in unreadable) + ")")
    return "\n".join(profile) + "\n"


def maintenance_env(manifest, provider_env, scratch=None):
    """The allowlisted maintenance launch environment; os.environ is never
    consulted. PATH is the fixed system path plus the directory of each
    runtime read root that is an executable file (only when the caller lists
    it); HOME and TMPDIR sit inside the lexicographically first normalized
    write root (the controller creates them, Task 3b) UNLESS `scratch` names
    the task's attempt scratch explicitly — a write root — in which case both
    are pinned inside it (3b-2 review carry-over: the second write root, the
    isolated pi-memory store, can sort first, and a child's HOME must never
    land in the store); LANG/LC_ALL are fixed; and from provider_env only
    MAINTENANCE_PROVIDER_ENV_ALLOWLIST names are copied. Everything else —
    CLAUDE*, CODEX*, AGENT_MANAGER_*, SSH_AUTH_SOCK, GIT_*, cloud credentials
    — is dropped because it is never copied."""
    normalized = _normalize_manifest(manifest)
    base = Path(normalized["write_roots"][0])
    if scratch is not None:
        resolved = _resolved(Path(scratch))
        if resolved not in normalized["write_roots"]:
            raise BoundaryError(
                f"the maintenance scratch must be one of the manifest's write roots: {scratch}")
        base = Path(resolved)
    path = MAINTENANCE_SYSTEM_PATH.split(os.pathsep)
    for root in normalized["runtime_read_roots"]:
        executable = Path(root)
        if executable.is_file() and os.access(executable, os.X_OK) and str(executable.parent) not in path:
            path.append(str(executable.parent))
    env = {"PATH": os.pathsep.join(path), "HOME": str(base / "home"), "TMPDIR": f"{base}/tmp/",
           "LANG": MAINTENANCE_LOCALE, "LC_ALL": MAINTENANCE_LOCALE}
    for name in MAINTENANCE_PROVIDER_ENV_ALLOWLIST:
        value = (provider_env or {}).get(name)
        if value:
            env[name] = str(value)
    return env


def _sandboxed(profile, argv):
    """One probe run under the profile; a probe that cannot even run is a
    BoundaryError, never a silent pass."""
    try:
        return subprocess.run([SANDBOX_EXEC, "-p", profile, *argv], capture_output=True,
                              text=True, timeout=MAINTENANCE_PROBE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BoundaryError(f"the sandbox probe could not run: {exc}") from exc


def _probe_detail(result):
    """How a failed probe died: exit status, or the killing signal, plus the
    last stderr line — a SIGABRT with empty stderr must still be readable in
    the refusal (the 2026-11-07 outer-host run showed an empty detail)."""
    if result.returncode < 0:
        try:
            name = signal.Signals(-result.returncode).name
            status = f"killed by {name} (signal {-result.returncode})"
        except ValueError:
            status = f"killed by signal {-result.returncode}"
    else:
        status = f"exit status {result.returncode}"
    lines = (result.stderr or "").strip().splitlines()
    return f"{status}: {lines[-1][:200]}" if lines else status


def preflight_read_isolation(profile, canary_dir):
    """Prove the profile denies reads outside every root, or refuse to launch.

    A task-owned canary is created in a fresh temporary directory inside the
    caller-owned `canary_dir` (outside every root); /bin/cat on it under the
    profile must fail while /bin/cat /dev/null — a read the fixed system set
    allows — still succeeds, so a denied canary cannot be mistaken for a
    probe that never ran. Nothing is cached across manifests or profiles."""
    root = Path(canary_dir)
    if not root.is_dir():
        raise BoundaryError(f"the read-isolation canary directory does not exist: {root}")
    probe = Path(tempfile.mkdtemp(prefix="maintenance-preflight-", dir=str(root)))
    try:
        canary = probe / "canary.txt"
        canary.write_text("maintenance read-isolation canary; a sandboxed child must not read this\n")
        control = _sandboxed(profile, ["/bin/cat", "/dev/null"])
        denied = _sandboxed(profile, ["/bin/cat", str(canary)])
    finally:
        shutil.rmtree(probe, ignore_errors=True)
    if control.returncode != 0:
        raise BoundaryError(f"read-isolation preflight could not run under this profile: "
                            f"{_probe_detail(control)}")
    if denied.returncode == 0:
        raise BoundaryError("the profile reads a file outside every declared root; refusing to launch")


def maintenance_command(manifest, argv, *, runtime, protected=(), canary_dir=None, library_paths=(),
                        maintenance_storage=None, pi_release_root=None):
    """The sandbox-exec launch of argv under the maintenance profile — built
    only after preflight_read_isolation proved the profile denies outside
    reads (canary_dir defaults to the system temp directory, which no valid
    root set contains; a canary inside a root makes the preflight fail
    closed). `runtime` (with `protected`) is required: the manifest's
    isolation rules are always validated before any profile is built, never
    skipped, `library_paths` (executable_library_paths) is forwarded so the
    launch profile carries the linked libraries' symlink-hop literals, and
    `maintenance_storage` is forwarded so the write excuse matches the one
    the controller validated, and `pi_release_root` (the resolver's current
    Pi release) so the ~/.pi release-slice exemption matches too. There is
    deliberately no profile override — the launched profile is always the
    one derived from the validated manifest."""
    if not isinstance(argv, (list, tuple)) or not argv:
        raise BoundaryError(f"the launch argv must be a non-empty list, not {argv!r}")
    manifest = validate_maintenance_manifest(manifest, runtime=runtime, protected=protected,
                                              maintenance_storage=maintenance_storage,
                                              pi_release_root=pi_release_root)
    profile = maintenance_profile(manifest, library_paths=library_paths)
    preflight_read_isolation(profile, Path(canary_dir) if canary_dir is not None
                             else Path(tempfile.gettempdir()))
    return [SANDBOX_EXEC, "-p", profile, *(str(part) for part in argv)]

