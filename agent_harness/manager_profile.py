"""Offline manager profile resolution (Stage 5 / Task 1a).

`resolve_profile` inventories, for one host (`codex` or `claude`) and one
mode (`interactive` or `headless`), what a manager session over a folder
would get: the host CLI version, the installed integrations (Context Mode,
RTK, OCR, Basic Memory, Ponytail, Superpowers, pi-memory), the instruction
files the host reads, the MCP servers it would launch, the permission roots
the existing `Boundary` grants, its hooks, and the launch surface the
harness's current manager command (`providers.CLIProviders.manager_command`)
actually produces. `compare_profiles` names the exact capability that
differs between two such profiles, so parity problems surface before launch
(Task 1c holds on them instead of silently launching less).

Discovery is offline and strictly read-only. It reads host configuration
files under CODEX_HOME / CLAUDE_CONFIG_DIR (defaulting to the real home, the
same variables `sandbox.SUPERVISOR_CONFIG_VARS` names) and runs only
version/flag probes that cannot spend model tokens (`<cli> --version`,
`ocr review --help`) with a short timeout. It never launches a model, never
writes or repairs a host configuration, and never carries a secret value:
credentials appear only as references (environment variable names, argument
positions) and SHA-256 hashes, and MCP environment blocks are reduced to
names plus value hashes. Facts that cannot be determined offline become
`limitations` entries; a missing REQUIRED integration is reported distinctly
in `required_missing`, never as a plain limitation and never as an exception.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

from .config import Config
from .context import CREDENTIAL_NAME_PART_RE  # re-exported: 6d moved the rule to its owner
from .folder import Folder
from .hook_install import is_marked
from .paths import cache_root
from . import memory  # claude-mem's read-only adapter (6d: module level — context no longer imports this module, the cycle is gone)
from .sandbox import (SUPERVISOR_CONFIG_VARS, Boundary, BoundaryError,
                      check_grant, host_private_paths)

PROFILE_VERSION = 1
HOSTS = ("codex", "claude", "pi", "jcode")
MODES = ("interactive", "headless")
PROBE_TIMEOUT_SECONDS = 10
# Bounded fingerprints: enough to distinguish real changes without hashing an
# unbounded store on every resolve.
FINGERPRINT_FILE_LIMIT = 512

CODEX_VERSION_RE = re.compile(r"codex-cli\s+v?(\S+)", re.I)
VERSION_RE = re.compile(r"v?(\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.-]+)?)")
ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
# CREDENTIAL_NAME_PART_RE lives in context.py (6d): this module re-exports it.
FLAG_NAME_RE = re.compile(r"^--?([A-Za-z0-9][A-Za-z0-9_.-]*)")
INLINE_FLAG_RE = re.compile(r"^(--[^=]+)=(.*)$", re.S)
CREDENTIAL_VALUE_RE = re.compile(r"^sk-[A-Za-z0-9_-]{8,}$")
LONG_OPAQUE_RE = re.compile(r"^[A-Za-z0-9+/_=-]{32,}$")
URL_CREDENTIAL_RE = re.compile(r"://[^/@:\s]+:[^/@\s]+@")

# The launch surface the harness's manager command produces per host and
# mode, as of Stage 5 Task 1c (option A, full parity): a headless manager
# loads the same integrations as the user's interactive host — user
# configuration, rules and MCP servers (Codex: also plugins, hooks, apps and
# memories; the features the harness rules forbid stay disabled and the
# execution surface is pinned through -c overrides). Claude headless keeps
# `--restricted`, which (verified offline from claude 2.1.318 --help) ignores
# user, project and local settings files while managed settings and
# `--settings` still apply, so settings-defined hooks cannot run there.
LAUNCH_SURFACE = {
    "codex": {
        "interactive": {"user_config": "loaded", "user_rules": "loaded",
                        "user_mcp_servers": "loaded", "hooks": "enabled",
                        "permission_prompts": "possible"},
        "headless": {"user_config": "loaded", "user_rules": "loaded",
                     "user_mcp_servers": "loaded", "hooks": "enabled",
                     "permission_prompts": "none"},
    },
    "claude": {
        "interactive": {"user_config": "loaded", "user_rules": "loaded",
                        "user_mcp_servers": "loaded", "hooks": "enabled",
                        "permission_prompts": "possible"},
        "headless": {"user_config": "loaded", "user_rules": "loaded",
                     "user_mcp_servers": "loaded",
                     "hooks": "ignored by --restricted (settings files; --settings still applies)",
                     "permission_prompts": "none"},
    },
}
LAUNCH_BASIS = ("agent_harness.providers.CLIProviders.manager_command "
                "(Stage 5 Task 1c option-A parity launch)")

# Directory-based integration sources, and the optional PATH-probed tools.
# Context Mode is looked up in the host configuration as well (a Claude
# enabledPlugins entry or a Codex config/mcp reference).
SOURCE_INTEGRATIONS = ("superpowers", "ponytail", "pi_memory")

#: Stage 5 Task 6b: Context Mode, the manager-side output filter, resolved
#: as a component from each host's own plugin configuration (read-only).
#: The tool inventory is the checkout's TOOL_ORDER (verified offline at
#: commit 157464a3, plugins/claude-code/server.mjs); the per-host spelling
#: follows the hosts' naming rules, both verified offline: Claude Code
#: prefixes plugin MCP tools mcp__plugin_<plugin>_<server>__<tool> (the
#: installed claude binary's own plugin allow rules spell them
#: mcp__plugin_claude-test_browser__...), and codex-cli 0.166.0 keeps
#: standard mcp__<server>__<tool> ids for plugin-provided MCP tools (its own
#: usage text, read from the binary).
CONTEXT_MODE_PLUGIN_ID = "context-mode"
CONTEXT_MODE_SERVER = "context-mode"
CONTEXT_MODE_PLUGIN_TOOLS = ("ctx_execute", "ctx_batch", "ctx_index", "ctx_search",
                             "ctx_resume", "ctx_stats", "ctx_doctor", "ctx_upgrade",
                             "ctx_purge")
CONTEXT_MODE_HEADLESS_CODEX_BASIS = (
    "option A (Task 1c): the headless parity launch loads the user's "
    "configuration and plugins, so the enabled plugin loads; the MCP servers "
    "a plugin starts run with the user's own permissions, outside the "
    "agent_manager permission profile, which confines only Codex's own "
    "shell/exec tool")
CONTEXT_MODE_HEADLESS_CLAUDE_BASIS = (
    "--restricted ignores the user, project and local settings files that "
    "carry enabledPlugins (verified offline from the installed claude CLI's "
    "--help), and the launch's --settings payload enables no plugins, so "
    "Context Mode is not available in the headless launch")

#: Stage 5 Task 3c: claude-mem, the read-only memory backend — resolved as a
#: component per host and mode from each host's own plugin configuration
#: (read-only), the discovered Pi extension workers may load, and the local
#: worker's health. The harness never writes claude-mem and never treats its
#: content as authority; all controller access is loopback HTTP through
#: agent_harness.memory.
CLAUDE_MEM_PLUGIN_PREFIX = "claude-mem@"
CLAUDE_MEM_EXTENSION = "claude-mem"
CLAUDE_MEM_BOUNDARY = ("loopback HTTP from the controller only (read-only search and "
                       "observation fetch); the harness never writes claude-mem and its "
                       "content is never authority over controller state")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _config_root(host: str) -> Path:
    """The host's configuration directory: CODEX_HOME / CLAUDE_CONFIG_DIR when
    set (the variables `SUPERVISOR_CONFIG_VARS` names), else the home default."""
    variable = SUPERVISOR_CONFIG_VARS[host]
    value = os.environ.get(variable)
    if value:
        return Path(value).expanduser()
    return Path.home() / (".codex" if host == "codex" else ".claude")


def _read_json(path: Path):
    """A settings-shaped JSON object, or None when missing/unreadable/invalid."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_toml(path: Path):
    """A parsed TOML document, or None when missing/unreadable/invalid."""
    try:
        with open(path, "rb") as file:
            return tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        return None


def _probe(binary: str, args, cwd=None):
    """One whitelisted probe: `(status, first_output_line)`; never raises,
    never spends tokens (`--version` / help-flag checks only). `cwd` is the
    neutral working directory the resolver provides so a probed CLI never
    runs in (or writes into) the caller's own working directory."""
    if shutil.which(binary) is None:
        return "missing", None
    try:
        result = subprocess.run([binary, *args], capture_output=True, text=True,
                                timeout=PROBE_TIMEOUT_SECONDS, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", None
    if result.returncode != 0:
        return "unknown", None
    lines = (result.stdout or "").strip().splitlines()
    return "present", (lines[0].strip() if lines else None)


def _probe_dir(cfg: Config, host: str):
    """A short-lived neutral working directory for this resolution's version
    probes (Stage 5 Task 1c correction round), inside controller storage when
    a location is known: beside a caller-isolated host configuration (the
    CODEX_HOME/CLAUDE_CONFIG_DIR the environment names — controller storage
    for the qualification driver, a temp world in tests), else the configured
    scratch dir, else the system temp. Never the user's home: the default
    home fallback gets no directory beside it. The directory is created and
    removed by the caller (resolve_profile)."""
    variable = SUPERVISOR_CONFIG_VARS.get(host)
    isolated = os.environ.get(variable) if variable else None
    base = Path(isolated).expanduser().parent if isolated else (
        Path(cfg.scratch_dir).expanduser() if cfg.scratch_dir else None)
    try:
        return Path(tempfile.mkdtemp(prefix="manager-profile-probe-", dir=base))
    except OSError:
        return None  # an unusable base never blocks resolution; system cwd it is


def _parse_version(host: str, line):
    if not line:
        return None
    if host == "codex":
        match = CODEX_VERSION_RE.search(line)
        if match:
            return match[1]
    match = VERSION_RE.search(line)
    return match[1] if match else line


def _scrub_url(text: str) -> str:
    return URL_CREDENTIAL_RE.sub("://[redacted-credential]@", text)


def _is_credential_flag(arg):
    """Whether `arg` is a flag whose NAME carries a credential word (key,
    token, secret, password, passwd, credential, auth) — `--anthropic-api-key`,
    `--gh-token`, the `--flag=value` form alike. Matched on the name alone,
    so a benign value after an unrelated flag is never touched."""
    if not isinstance(arg, str):
        return False
    match = FLAG_NAME_RE.match(arg)
    return bool(match and CREDENTIAL_NAME_PART_RE.search(match[1]))


def _argument_shape(args):
    """Per-argument launch shape: literals, environment references and
    redacted credentials (position reference plus value hash), never a raw
    credential value."""
    shape = []
    for index, value in enumerate(args):
        if not isinstance(value, str):
            shape.append({"kind": "literal", "value": value})
            continue
        references = [a or b for a, b in ENV_REF_RE.findall(value)]
        previous = args[index - 1] if index else None
        inline = INLINE_FLAG_RE.match(value)
        inline_credential = bool(inline and _is_credential_flag(inline[1]))
        # A previous `--flag=value` is self-contained: it never consumes the
        # next argument as its value.
        takes_value = (isinstance(previous, str) and _is_credential_flag(previous)
                       and not INLINE_FLAG_RE.match(previous))
        credential = (takes_value
                      or inline_credential
                      or CREDENTIAL_VALUE_RE.match(value) or LONG_OPAQUE_RE.match(value))
        if references:
            shape.append({"kind": "env_reference", "reference": ", ".join(references)})
        elif inline_credential:
            shape.append({"kind": "redacted", "reference": f"args[{index}] ({inline[1]})",
                          "sha256": _sha256(inline[2])})
        elif credential:
            shape.append({"kind": "redacted", "reference": f"args[{index}]",
                          "sha256": _sha256(value)})
        else:
            shape.append({"kind": "literal", "value": _scrub_url(value)})
    return shape


def _mcp_entry(name, record, source: Path):
    """Sanitized launch metadata for one MCP server: name, command, argument
    shape, environment references with value hashes, and the SHA-256 of that
    sanitized launch record. Environment values never appear."""
    command = record.get("command") if isinstance(record, dict) else None
    args = record.get("args") if isinstance(record, dict) else None
    args = args if isinstance(args, list) else []
    env = record.get("env") if isinstance(record, dict) else None
    env = env if isinstance(env, dict) else {}
    sanitized = {"name": name,
                 "type": record.get("type", "stdio") if isinstance(record, dict) else "stdio",
                 "command": command if isinstance(command, str) else None,
                 "argument_shape": _argument_shape(args),
                 "env": [{"name": key, "sha256": _sha256(value if isinstance(value, str)
                                                         else json.dumps(value, sort_keys=True))}
                         for key, value in sorted(env.items())]}
    sanitized["launch_record_sha256"] = _sha256(json.dumps(sanitized, sort_keys=True))
    sanitized["source"] = str(source)
    return sanitized


def _mcp_servers(host: str, root: Path):
    """The MCP servers the host would launch from user configuration, sorted
    by name. Later files win on a name clash (Claude keeps servers in both
    `.claude.json` and `settings.json`)."""
    merged = {}
    if host == "codex":
        document = _read_toml(root / "config.toml")
        servers = document.get("mcp_servers") if isinstance(document, dict) else None
        if isinstance(servers, dict):
            for name, record in servers.items():
                merged[name] = (record, root / "config.toml")
    else:
        for name in (".claude.json", "settings.json"):
            document = _read_json(root / name)
            servers = document.get("mcpServers") if isinstance(document, dict) else None
            if isinstance(servers, dict):
                for name_, record in servers.items():
                    merged[name_] = (record, root / name)
    return [_mcp_entry(name, record, source) for name, (record, source) in sorted(merged.items())]


def _instruction_sources(host: str, root: Path, folder: Path):
    """The instruction files the host reads: the project file in the folder
    and the user file in the host's configuration directory."""
    name = "AGENTS.md" if host == "codex" else "CLAUDE.md"
    sources = []
    for scope, path in (("project", folder / name), ("user", root / name)):
        try:
            digest = _sha256(path.read_text(encoding="utf-8")) if path.is_file() else None
        except (OSError, UnicodeError):
            digest = None
        sources.append({"scope": scope, "path": str(path), "present": digest is not None,
                        "sha256": digest})
    return sources


def _tree_fingerprint(root: Path, pattern: str = "*"):
    """A deterministic content fingerprint of a source tree: the SHA-256 of
    its sorted (path, file hash) pairs, bounded to FINGERPRINT_FILE_LIMIT
    files so an unbounded store cannot stall discovery."""
    if not root.is_dir():
        return None
    pairs = []
    for path in sorted(root.rglob(pattern))[:FINGERPRINT_FILE_LIMIT]:
        if not path.is_file():
            continue
        try:
            pairs.append(f"{path.relative_to(root)}:{_sha256(path.read_text(encoding='utf-8', errors='replace'))}")
        except OSError:
            continue
    return _sha256("\n".join(pairs))


def _skills_fingerprint(root: Path):
    return _tree_fingerprint(root / "skills", "SKILL.md")


def _hooks(host: str, root: Path):
    """Installed trypulacion hooks (marker-scoped, the `hook_install`
    shapes; both the current and the former marker) and how far trust can
    be determined offline."""
    path = root / ("settings.json" if host == "claude" else "hooks.json")
    document = _read_json(path) or {}
    hooks = document.get("hooks")
    events = set()
    if isinstance(hooks, dict):
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for handler in group.get("hooks") or []:
                    command = handler.get("command") if isinstance(handler, dict) else None
                    # The installer's ownership rule: exactly the reserved
                    # prefix hook_install generates, never a substring match
                    # (a command that merely mentions the marker is foreign).
                    if isinstance(command, str) and is_marked(command):
                        events.add(event)
    installed = bool(events)
    if host == "claude":
        trusted = installed
        basis = ("settings-resident hooks run without a separate trust grant"
                 if installed else "no marked trypulacion hooks in settings.json")
    else:
        trusted = None
        basis = ("Codex runs hooks only after you trust them (/hooks); the trust "
                 "state is not exposed offline" if installed
                 else "no marked trypulacion hooks in hooks.json")
    return {"installed": installed, "events": sorted(events), "trusted": trusted,
            "basis": basis}


def _permission_roots(cfg: Config, folder: Path, limitations: list):
    """The writable/protected roots this session's `Boundary` grants, from
    the same construction the engine uses, without creating anything."""
    scratch = (Path(cfg.scratch_dir).expanduser() if cfg.scratch_dir else cache_root() / "scratch")
    runtime = Path(__file__).resolve().parent.parent
    grants = []
    for raw in cfg.standing_grants.get("paths", []):
        try:
            grants.append(check_grant(raw, runtime))
        except BoundaryError as exc:
            limitations.append({"capability": "permission_roots",
                                "reason": f"standing grant refused: {raw} ({exc})"})
    project = Folder(folder)
    protected_dirs, protected_files = project.protected()
    boundary = Boundary(project.path, scratch, grants, protected_dirs, protected_files)
    return {"read": "all except host_private",
            "writable": [str(path) for path in boundary.roots],
            "protected_dirs": [str(path) for path in protected_dirs],
            "protected_files": [str(path) for path in protected_files],
            "host_private": [str(path) for path in host_private_paths()]}


def _context_mode_plugin_entries(host, root, settings):
    """The context-mode@ plugin entries of one host's own configuration:
    ``{name: enabled}`` (Claude: settings.json enabledPlugins; Codex:
    config.toml [plugins]), plus the where-line the basis names."""
    if host == "claude":
        plugins = settings.get("enabledPlugins") if isinstance(settings, dict) else None
        where = f"{root}/settings.json enabledPlugins"
        return ({name: value is True for name, value in (plugins or {}).items()
                 if isinstance(name, str)
                 and name.startswith(CONTEXT_MODE_PLUGIN_ID + "@")}, where)
    document = _read_toml(root / "config.toml") or {}
    plugins = document.get("plugins")
    entries = {}
    if isinstance(plugins, dict):
        for name, value in plugins.items():
            if isinstance(name, str) and name.startswith(CONTEXT_MODE_PLUGIN_ID + "@"):
                entries[name] = isinstance(value, dict) and value.get("enabled") is True
    return entries, f"{root}/config.toml [plugins]"


def _context_mode_install_record(root):
    """Claude's newest installed-plugins record for context-mode@ (its cache
    copy, version and recorded commit), or None; Codex keeps no such file."""
    document = _read_json(root / "plugins" / "installed_plugins.json")
    records = document.get("plugins") if isinstance(document, dict) else None
    found = [item for name, items in (records or {}).items()
             if isinstance(name, str) and name.startswith(CONTEXT_MODE_PLUGIN_ID + "@")
             and isinstance(items, list)
             for item in items if isinstance(item, dict)]
    if not found:
        return None
    return max(found, key=lambda item: str(item.get("lastUpdated")
                                            or item.get("installedAt") or ""))


def _context_mode_source(host, root, record):
    """The plugin's source checkout path from the host's own configuration
    (Claude: known_marketplaces.json installLocation; Codex: config.toml
    [marketplaces] source), or the installed cache path, or None."""
    if host == "claude":
        marketplaces = _read_json(root / "plugins" / "known_marketplaces.json") or {}
        for name, entry in marketplaces.items():
            if not isinstance(entry, dict) or CONTEXT_MODE_PLUGIN_ID not in str(name):
                continue
            source = entry.get("installLocation")
            if not isinstance(source, str):
                nested = entry.get("source")
                source = nested.get("path") if isinstance(nested, dict) else None
            if isinstance(source, str):
                return source
    else:
        document = _read_toml(root / "config.toml") or {}
        for name, entry in (document.get("marketplaces") or {}).items():
            if not isinstance(entry, dict) or CONTEXT_MODE_PLUGIN_ID not in str(name):
                continue
            source = entry.get("source")
            if isinstance(source, str):
                return source
    if isinstance(record, dict) and isinstance(record.get("installPath"), str):
        return record["installPath"]
    return None


def _plugin_manifest(path):
    """(version, server names) from a checkout's Claude plugin manifest, or
    (None, ()) when unreadable: the MCP server registration the tool names
    are built from."""
    manifest = _read_json(Path(path) / ".claude-plugin" / "plugin.json")
    if not isinstance(manifest, dict):
        return None, ()
    servers = manifest.get("mcpServers")
    names = tuple(sorted(servers)) if isinstance(servers, dict) else ()
    version = manifest.get("version")
    return (version if isinstance(version, str) else None), names


def _git_head_commit(path):
    """The commit a local checkout sits at, from its .git files only (HEAD,
    the ref it names as a loose file, then packed-refs); None when not
    determinable offline. No subprocess, no writes."""
    git = Path(path) / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if not head.startswith("ref: "):
        return head if re.fullmatch(r"[0-9a-f]{40}", head) else None
    ref = head[len("ref: "):].strip()
    try:
        loose = (git / ref).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        loose = None
    if loose and re.fullmatch(r"[0-9a-f]{40}", loose):
        return loose
    try:
        packed = (git / "packed-refs").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    for line in packed.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
            return parts[0]
    return None


def _context_mode_tool_names(host, server=None):
    """The exact tool names the host exposes for Context Mode's plugin."""
    name = server if server else CONTEXT_MODE_SERVER
    prefix = (f"mcp__plugin_{CONTEXT_MODE_PLUGIN_ID}_{name}__" if host == "claude"
              else f"mcp__{name}__")
    return [prefix + tool for tool in CONTEXT_MODE_PLUGIN_TOOLS]


def _context_mode_component(host, root, settings, mode):
    """The resolved Context Mode component for one host and mode: enabled in
    the host's own plugin configuration (read-only), the plugin source path
    and commit, the exact tool names the host exposes, and whether the
    mode's launch (Task 1c option A for headless) makes it available. A
    visible fact in every state — never an error."""
    entries, where = _context_mode_plugin_entries(host, root, settings)
    record = _context_mode_install_record(root) if host == "claude" else None
    source = _context_mode_source(host, root, record)
    if any(entries.values()):
        state = "enabled"
        basis = f"enabled in {where} ({', '.join(sorted(name for name, on in entries.items() if on))})"
    elif entries:
        state = "disabled"
        basis = f"configured but disabled in {where} ({', '.join(sorted(entries))})"
    else:
        state = "missing"
        basis = f"no {CONTEXT_MODE_PLUGIN_ID}@ plugin entry in {where}"
    commit = version = None
    servers = ()
    if source and Path(source).is_dir():
        commit = _git_head_commit(source)
        version, servers = _plugin_manifest(source)
    if commit is None and isinstance(record, dict) \
            and isinstance(record.get("gitCommitSha"), str):
        commit = record["gitCommitSha"]
    if version is None and isinstance(record, dict) \
            and isinstance(record.get("version"), str):
        version = record["version"]
    if mode == "headless":
        if host == "codex":
            available = state == "enabled"
            mode_basis = CONTEXT_MODE_HEADLESS_CODEX_BASIS
        else:
            available = False
            mode_basis = CONTEXT_MODE_HEADLESS_CLAUDE_BASIS
    else:
        available = state == "enabled"
        mode_basis = "the interactive host loads its own plugin configuration"
    return {"enabled": state == "enabled", "state": state, "basis": basis,
            "source_path": source,
            "installed_path": (record.get("installPath") if isinstance(record, dict)
                                and isinstance(record.get("installPath"), str) else None),
            "commit": commit, "version": version,
            "tools": _context_mode_tool_names(host, servers[0] if servers else None),
            "available_in_mode": available, "mode_basis": mode_basis}


def _claude_mem_plugin_entries(host, root, settings, folder):
    """The claude-mem@ plugin entries of the host's own configuration, read
    offline: ``{name: enabled}`` plus the where-line the basis names.
    Claude reads ``enabledPlugins`` in the user settings under `root` AND the
    project ``.claude/settings.json``; Codex reads ``[plugins]`` in the
    global ``config.toml`` AND the project ``.codex/config.toml``."""
    entries, scopes = {}, []

    def claude_plugins(document, where):
        plugins = document.get("enabledPlugins") if isinstance(document, dict) else None
        found = {name: value is True for name, value in (plugins or {}).items()
                 if isinstance(name, str) and name.startswith(CLAUDE_MEM_PLUGIN_PREFIX)}
        if found:
            scopes.append(where)
        entries.update(found)

    def codex_plugins(document, where):
        plugins = document.get("plugins") if isinstance(document, dict) else None
        found = {}
        if isinstance(plugins, dict):
            for name, value in plugins.items():
                if isinstance(name, str) and name.startswith(CLAUDE_MEM_PLUGIN_PREFIX):
                    found[name] = isinstance(value, dict) and value.get("enabled") is True
        if found:
            scopes.append(where)
        entries.update(found)

    if host == "claude":
        claude_plugins(settings, f"{root}/settings.json enabledPlugins")
        claude_plugins(_read_json(Path(folder) / ".claude" / "settings.json"),
                      f"{folder}/.claude/settings.json enabledPlugins")
    else:
        codex_plugins(_read_toml(root / "config.toml"), f"{root}/config.toml [plugins]")
        codex_plugins(_read_toml(Path(folder) / ".codex" / "config.toml"),
                      f"{folder}/.codex/config.toml [plugins]")
    return entries, scopes


def _claude_mem_pi_workers():
    """What the harness's Pi workers get: the discovered claude-mem
    extension under the agent home (read-only presence check).
    Implementer and verify calls load it (extension discovery on); review
    roles run ``--no-extensions`` (Stage 5's reviewer change), so a fresh
    reviewer never receives injected implementer memories."""
    extension = Path(os.path.expanduser("~")) / ".pi" / "agent" / "extensions" / CLAUDE_MEM_EXTENSION
    present = extension.is_dir()
    return {"extension_present": present,
            "implementers": {"loads": present, "extension_discovery": True},
            "reviewers": {"loads": False, "extension_discovery": False},
            "basis": "implementers load the discovered extension; review roles run "
                     "--no-extensions (no injected implementer memories)"}


def _claude_mem_component(cfg, host, root, settings, mode, folder):
    """The resolved claude-mem component for one host and mode: plugin
    enablement in the host's own configuration (a visible fact, never an
    error), what Pi workers load, the local worker's health and version
    (one loopback probe), and the boundary line. Read-only."""
    entries, scopes = _claude_mem_plugin_entries(host, root, settings, folder)
    if any(entries.values()):
        state = "enabled"
        basis = f"enabled in {', '.join(scopes)}"
    elif entries:
        state = "disabled"
        basis = f"configured but disabled in {', '.join(scopes)}"
    else:
        state = "missing"
        basis = f"no {CLAUDE_MEM_PLUGIN_PREFIX} plugin entry in the {host} configuration"
    return {"enabled": state == "enabled", "state": state, "basis": basis,
            "plugin_entries": {name: enabled for name, enabled in sorted(entries.items())},
            "pi_workers": _claude_mem_pi_workers(),
            "worker": memory.worker_health(),
            "boundary": CLAUDE_MEM_BOUNDARY}


def _integration_entries(cfg: Config, host: str, root: Path, settings, folder: Path,
                         limitations: list, probe_dir=None, context_mode=None):
    """Every integration the profile inventories, with a status that is one
    of present / missing / unknown (unknown = configured but not provable
    offline). Required entries never add a limitation; optional ones do.
    Also returns the resolved worker output filter (Stage 5 Task 6a): the
    "rtk" entry's probe decides "rtk" or None."""
    entries = []

    def add(entry_id, required, status, version=None, detail=None, fingerprint=None):
        entries.append({"id": entry_id, "required": required, "status": status,
                        "version": version, "detail": detail, "fingerprint": fingerprint})

    required_sources = set()

    for key in SOURCE_INTEGRATIONS:
        value = cfg.integration_sources.get(key) or (cfg.memory_dir if key == "pi_memory" else None)
        path = Path(value).expanduser() if value else None
        present = path is not None and path.is_dir()
        fingerprint = (_skills_fingerprint(path) if key in ("superpowers", "ponytail") and present
                       else _tree_fingerprint(path) if present else None)
        add(key, key in required_sources, "present" if present else "missing",
            detail="configured integration source" if present else None,
            fingerprint=fingerprint)

    # Context Mode: the manager-side output filter, resolved from the host's
    # own plugin configuration (Stage 5 Task 6b). Enabled or disabled is a
    # visible component fact, never an error; a host with no plugin entry at
    # all falls back to the PATH probe and the config-reference signals.
    component = context_mode or {"state": "missing", "basis": None}
    if component["state"] == "untrusted":
        add("context_mode", False, "unknown", detail=component["basis"])
    elif component["state"] in ("enabled", "disabled"):
        add("context_mode", False, "present", version=component.get("version"),
            detail=component["basis"])
    else:
        status, line = _probe("context-mode", ["--version"], cwd=probe_dir)
        configured = False
        if host == "claude":
            plugins = settings.get("enabledPlugins") if isinstance(settings, dict) else None
            configured = isinstance(plugins, dict) and any(
                "context-mode" in str(name) and enabled is True
                for name, enabled in plugins.items())
        else:
            document = _read_toml(root / "config.toml")
            configured = isinstance(document, dict) and (
                "context_mode" in document
                or any("context-mode" in str(name) for name in
                       (document.get("mcp_servers") or {})))
        if status == "present":
            add("context_mode", False, "present", version=_parse_version(None, line),
                detail="path probe")
        elif configured:
            add("context_mode", False, "present", detail=f"configured in {host} host settings")
        else:
            add("context_mode", False, "missing" if status == "missing" else "unknown",
                detail="no plugin configuration and no PATH executable")

    # The installed Pi itself (s5-pi-managed-install): the one resolver
    # names the version and layout of the install worker launches use.
    # Inventory only — worker argv keeps the pi_bin spelling; this entry
    # never rewrites a launch.
    from .providers import PiPackageError, resolve_pi_package
    try:
        resolved_pi = resolve_pi_package(getattr(cfg, "pi_bin", None))
        add("pi", False, "present", version=resolved_pi["version"],
            detail=(f"{resolved_pi['layout']} install"
                    + (f" (release {resolved_pi['release_dir']})"
                       if resolved_pi["release_dir"] else "")))
    except PiPackageError as exc:
        add("pi", False, "missing", detail=str(exc))

    # Stage 5 Task 6a: the same probe also resolves the WORKER output filter
    # this profile's launches would use — "rtk" only when the installed rtk
    # is >= 1.1.0 AND the extension probe passes (Stage 5 carry-over: the
    # probe's cached result — read-only here, resolution never launches it —
    # or the AGENT_MANAGER_RTK_PROBE override), else null — the qualification
    # line for worker launches, with the probe status recorded on it.
    status, line = _probe("rtk", ["--version"], cwd=probe_dir)
    version = _parse_version(None, line)
    parsed = None
    # Item 6c: the RTK plugin's qualification surface loads through the
    # lookup only; with the plugin disabled the filter resolves to null
    # without the plugin module ever being imported.
    from .plugins import plugin
    rtk_plugin = plugin("rtk", cfg, Folder(folder).root)
    filters = rtk_plugin.output_filters if rtk_plugin is not None else None
    if filters is not None:
        if line:
            parsed = filters.parse_rtk_version(line)
        probe = filters.extension_probe(filters.probe_cache_path(cfg))
        version_ok = parsed is not None and parsed[:2] >= filters.MIN_RTK_VERSION[:2]
        filter_value = "rtk" if (version_ok and probe["status"] == "pass") else None
        # The probe line names the Pi version the capture contract was qualified
        # against (s5-pi-managed-install scope 4) when the probe recorded one.
        probe_line = probe["status"] + (f" on Pi {probe['pi_version']}"
                                        if probe.get("pi_version") else "")
    else:
        probe, filter_value, probe_line = {"status": "off"}, None, "off"
    detail = None
    if status == "present":
        detail = (f"path probe; worker output filter: {filter_value or 'null'} "
                  f"(needs {'>= ' + '.'.join(map(str, filters.MIN_RTK_VERSION)) if filters else 'a qualifying rtk'} "
                  f"and the extension probe); "
                  f"extension probe: {probe_line}")
    add("rtk", False, status, version=version, detail=detail)
    if filters is not None:
        rtk_filter = {"value": filter_value,
                      "reason": (f"rtk {version} qualifies (>= 1.1.0) and the extension probe passed"
                                 if filter_value
                                 else (f"rtk {version} qualifies (>= 1.1.0) but the extension probe is "
                                       f"{probe['status']}; run `python3 agent_harness/output_filters.py "
                                       "probe` and re-resolve" if version_ok
                                 else "no qualified rtk (>= 1.1.0) on PATH; worker command "
                                      "output passes through unfiltered")),
                      "version": version, "probe": probe["status"]}
    else:
        rtk_filter = {"value": None,
                      "reason": "rtk is disabled (plugins.rtk.enabled); worker command "
                                "output passes through unfiltered",
                      "version": version, "probe": "off"}

    status, line = _probe("ocr", ["--version"], cwd=probe_dir)
    review, _ = _probe("ocr", ["review", "--help"], cwd=probe_dir)
    add("ocr", False, status, version=_parse_version(None, line),
        detail=(f"path probe; review --help {review}"
                if status == "present" else None))

    notes = (Path(cfg.memory_dir).expanduser().parent / "basic_memory" / folder.name
             if cfg.memory_dir else None)
    status, line = _probe("basic-memory", ["--version"], cwd=probe_dir)
    notes_present = notes is not None and notes.is_dir()
    if notes_present or status == "present":
        add("basic_memory", False, "present", version=_parse_version(None, line),
            detail=("shared notes root present" if notes_present else "CLI present"),
            fingerprint=_tree_fingerprint(notes) if notes_present else None)
    else:
        add("basic_memory", False, status)

    entries.sort(key=lambda entry: entry["id"])
    for entry in entries:
        if entry["status"] == "present" or entry["required"]:
            continue
        reason = {"missing": f"{entry['id']} is not installed or configured; "
                             "the capability it provides is unavailable",
                  "unknown": f"{entry['id']} is configured but its state cannot "
                             "be determined offline"}.get(entry["status"], "")
        if reason and entry["id"] in _HOLD_FIXES:
            reason += "; " + _HOLD_FIXES[entry["id"]]
        if reason:
            limitations.append({"capability": entry["id"], "reason": reason})
    return entries, rtk_filter


def resolve_profile(cfg: Config, *, host: str, mode: str, folder: Path) -> dict:
    """Resolve the offline manager profile for one host and mode over
    `folder`. Read-only; raises ValueError for an unknown host or mode, or
    for a folder outside a Git repository (the same rule `Folder` enforces
    everywhere); everything else is recorded, never raised."""
    if host not in HOSTS:
        raise ValueError(f"host must be one of {HOSTS}, got {host!r}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    folder = Path(folder)
    if host in ("pi", "jcode"):
        if mode != "headless":
            raise ValueError(f"{host} manager profile supports headless mode only")
        from .runtimes.pi import pi_version
        probe_dir = _probe_dir(cfg, host)
        try:
            if host == "pi":
                binary = cfg.pi_bin
                version = pi_version(binary, cwd=probe_dir) if probe_dir else None
            else:
                from .jcode import parse_jcode, resolve_jcode_bin
                from .runtimes.jcode import manager_jcode_version
                settings = parse_jcode(cfg.jcode)
                binary = str(resolve_jcode_bin(settings) or settings["bin"])
                version = manager_jcode_version(binary, cwd=probe_dir) if probe_dir else None
            status = "missing" if not shutil.which(binary) else "present" if version else "unknown"
            line = version
        finally:
            if probe_dir is not None:
                shutil.rmtree(probe_dir, ignore_errors=True)
        limitations = [{"capability": "discovery", "reason":
                        ("Pi manager launches with extensions, MCP, skills and context discovery disabled"
                         if host == "pi" else
                         "jcode manager uses an isolated home and does not import Claude MCP servers")}]
        entries = []
        for key in SOURCE_INTEGRATIONS:
            value = cfg.integration_sources.get(key) or (cfg.memory_dir if key == "pi_memory" else None)
            path = Path(value).expanduser() if value else None
            present = path is not None and path.is_dir()
            fingerprint = ((_skills_fingerprint(path) if key in ("superpowers", "ponytail")
                            else _tree_fingerprint(path)) if present else None)
            entries.append({"id": key, "required": False,
                            "status": "present" if present else "missing", "version": None,
                            "detail": "configured integration source" if present else None,
                            "fingerprint": fingerprint})
            if not present:
                limitations.append({"capability": key, "reason":
                                    f"{key} is unavailable; " + _HOLD_FIXES[key]})
        required_missing = [host] if status != "present" else []
        required_missing += sorted(entry["id"] for entry in entries
                                   if entry["required"] and entry["status"] != "present")
        return {"profile_version": PROFILE_VERSION, "host": host, "mode": mode,
                "host_cli": {"binary": binary, "status": status,
                             "version": (line if host == "jcode" else _parse_version(host, line)) if status == "present" else None},
                "integrations": entries, "context_mode": {}, "claude_mem": {},
                "worker_output_filter": {}, "required_missing": required_missing,
                "instruction_sources": [], "mcp_servers": [],
                "launch_surface": {"basis": LAUNCH_BASIS, "permission_prompts": "none"},
                "permission_roots": _permission_roots(cfg, folder, limitations),
                "hooks": {}, "limitations": limitations}
    limitations = []
    root = _config_root(host)
    settings = _read_json(root / "settings.json")

    # Every version probe runs from one short-lived neutral directory (never
    # the caller's cwd), inside controller storage when a location is known.
    probe_dir = _probe_dir(cfg, host)
    try:
        return _resolve_with(cfg, host, mode, folder, root, settings, probe_dir)
    finally:
        if probe_dir is not None:
            shutil.rmtree(probe_dir, ignore_errors=True)


def _resolve_with(cfg: Config, host: str, mode: str, folder: Path, root: Path,
                  settings, probe_dir):
    """The resolution proper, after resolve_profile prepared the probe dir."""
    limitations = []
    binary = getattr(cfg, f"{host}_bin")
    probe_status, line = _probe(binary, ["--version"], cwd=probe_dir)
    host_cli = {"binary": binary, "status": probe_status,
                "version": _parse_version(host, line) if probe_status == "present" else None}

    from .plugins import resolve_plugins
    plugin_settings = resolve_plugins(cfg, Folder(folder).root)
    context_mode = (_context_mode_component(host, root, settings, mode)
                    if plugin_settings["context_mode"]["enabled"] else
                    {"enabled": False, "state": "disabled", "basis": "disabled by harness profile",
                     "available_in_mode": False, "tools": []})
    claude_mem = (_claude_mem_component(cfg, host, root, settings, mode, folder)
                  if plugin_settings["claude_mem"]["enabled"] else
                  {"enabled": False, "state": "disabled", "basis": "disabled by harness profile",
                   "plugin_entries": {}, "pi_workers": {}, "worker": {}, "boundary": CLAUDE_MEM_BOUNDARY})
    for name, component in (("context_mode", context_mode), ("claude_mem", claude_mem)):
        if component.get("state") == "untrusted" or (component.get("enabled") and component.get("trusted") is False):
            component.update(state="untrusted", enabled=False, available_in_mode=False, tools=[])
            limitations.append({"capability": name, "reason":
                                f"{name} is untrusted and unavailable; trust it in the {host} host settings to use it"})
    entries, rtk_filter = _integration_entries(
        cfg, host, root, settings, folder, limitations, probe_dir=probe_dir,
        context_mode=context_mode)
    mcp = _mcp_servers(host, root)
    disabled_servers = [name.replace("_", "-") for name, component in
                        (("context_mode", context_mode), ("claude_mem", claude_mem))
                        if not plugin_settings[name]["enabled"] or component.get("state") == "untrusted"]
    mcp = [entry for entry in mcp if not any(name in entry["name"] for name in disabled_servers)]
    if not mcp:
        limitations.append({"capability": "mcp_servers",
                            "reason": f"no MCP servers found in the {host} configuration "
                                      f"under {root}"})
    instructions = _instruction_sources(host, root, folder)
    hooks = _hooks(host, root)
    if host == "codex" and hooks["trusted"] is None:
        limitations.append({"capability": "hooks.trust",
                            "reason": hooks["basis"]})
    permission_roots = _permission_roots(cfg, folder, limitations)
    if mode == "interactive":
        limitations.append({"capability": "permission_roots",
                            "reason": "interactive permission prompts can widen the roots at "
                                      "runtime; offline resolution cannot bound them"})
    else:
        limitations.append({"capability": "interactive_permission_prompts",
                            "reason": "headless mode cannot surface permission prompts "
                                      "(Codex approval_policy=\"never\", Claude "
                                      "--permission-prompts none); requests hold or fail"})
        if host == "codex":
            limitations.append({"capability": "launch:mcp_plugins_hooks",
                                "reason": "option A: the MCP servers, plugins, hooks, apps "
                                          "and memories Codex starts from the user's "
                                          "configuration run with the user's own "
                                          "permissions, outside the agent_manager "
                                          "permission profile, which confines only "
                                          "Codex's own shell/exec tool"})
        else:
            limitations.append({"capability": "launch:hooks",
                                "reason": "--restricted ignores user, project and local "
                                          "settings files (verified offline from claude "
                                          "2.1.318 --help), so settings-defined hooks "
                                          "cannot run; managed settings and --settings "
                                          "still apply"})
    if host == "codex" and _read_toml(root / "config.toml") is None:
        limitations.append({"capability": "host_config",
                            "reason": f"no readable config.toml under {root}"})
    if host == "claude" and settings is None:
        limitations.append({"capability": "host_config",
                            "reason": f"no readable settings.json under {root}"})

    required_missing = [host] if host_cli["status"] != "present" else []
    required_missing += sorted(entry["id"] for entry in entries
                               if entry["required"] and entry["status"] != "present")
    limitations.sort(key=lambda item: (item["capability"], item["reason"]))
    return {"profile_version": PROFILE_VERSION, "host": host, "mode": mode,
            "host_cli": host_cli,
            "integrations": entries,
            "context_mode": context_mode,
            "claude_mem": claude_mem,
            "worker_output_filter": rtk_filter,
            "required_missing": required_missing,
            "instruction_sources": instructions,
            "mcp_servers": mcp,
            "launch_surface": {"basis": LAUNCH_BASIS, **LAUNCH_SURFACE[host][mode]},
            "permission_roots": permission_roots,
            "hooks": hooks,
            "limitations": limitations}


def _mismatch(capability, interactive, headless, reason):
    return {"capability": capability, "interactive": interactive,
            "headless": headless, "reason": reason}


def _by_id(profile, section, key):
    return {entry[key]: entry for entry in profile.get(section, [])}


def compare_profiles(interactive: dict, headless: dict) -> dict:
    """Name the exact capability that differs between two resolved profiles.
    Mode-specific `limitations` are deliberately not compared (they differ by
    design); every substantive section is."""
    mismatches = []
    if interactive.get("profile_version") != headless.get("profile_version"):
        mismatches.append(_mismatch("profile_version", interactive.get("profile_version"),
                                    headless.get("profile_version"),
                                    "the profiles were resolved by different resolver versions"))
    if interactive.get("host") != headless.get("host"):
        mismatches.append(_mismatch("host", interactive.get("host"), headless.get("host"),
                                    "profiles of different hosts are never at parity"))
    for field in ("status", "version"):
        if interactive.get("host_cli", {}).get(field) != headless.get("host_cli", {}).get(field):
            mismatches.append(_mismatch(f"host_cli:{field}",
                                        interactive.get("host_cli", {}).get(field),
                                        headless.get("host_cli", {}).get(field),
                                        f"the host CLI {field} differs"))
            break
    left = _by_id(interactive, "integrations", "id")
    right = _by_id(headless, "integrations", "id")
    for entry_id in sorted(set(left) | set(right)):
        a = {k: left.get(entry_id, {}).get(k) for k in ("status", "version", "fingerprint")}
        b = {k: right.get(entry_id, {}).get(k) for k in ("status", "version", "fingerprint")}
        if a != b:
            reason = ("required integration missing in headless"
                      if right.get(entry_id, {}).get("status") != "present"
                      and right.get(entry_id, {}).get("required") else
                      f"integration {entry_id} status, version or fingerprint differs")
            mismatches.append(_mismatch(f"integration:{entry_id}", a or None, b or None, reason))
    left = _by_id(interactive, "instruction_sources", "scope")
    right = _by_id(headless, "instruction_sources", "scope")
    for scope in sorted(set(left) | set(right)):
        a = left.get(scope, {}).get("sha256")
        b = right.get(scope, {}).get("sha256")
        if a != b:
            mismatches.append(_mismatch(f"instructions:{scope}", a, b,
                                        f"the {scope} instruction source differs"))
    left = _by_id(interactive, "mcp_servers", "name")
    right = _by_id(headless, "mcp_servers", "name")
    for name in sorted(set(left) | set(right)):
        a = left.get(name, {}).get("launch_record_sha256")
        b = right.get(name, {}).get("launch_record_sha256")
        if a != b:
            mismatches.append(_mismatch(f"mcp:{name}", a, b,
                                        "the MCP launch record differs"
                                        if a and b else "the MCP server is missing on one side"))
    for field in ("installed", "trusted", "events"):
        a = interactive.get("hooks", {}).get(field)
        b = headless.get("hooks", {}).get(field)
        if a != b:
            mismatches.append(_mismatch(f"hooks:{field}", a, b,
                                        f"hooks {field} differs"))
    a = interactive.get("permission_roots", {}).get("writable")
    b = headless.get("permission_roots", {}).get("writable")
    if a != b:
        mismatches.append(_mismatch("permission_roots:writable", a, b,
                                    "the writable permission roots differ"))
    surface_a = {k: v for k, v in interactive.get("launch_surface", {}).items() if k != "basis"}
    surface_b = {k: v for k, v in headless.get("launch_surface", {}).items() if k != "basis"}
    for key in sorted(set(surface_a) | set(surface_b)):
        if surface_a.get(key) != surface_b.get(key):
            mismatches.append(_mismatch(f"launch:{key}", surface_a.get(key),
                                        surface_b.get(key),
                                        f"the launch surface differs for {key}"))
    return {"equal": not mismatches, "mismatches": mismatches}


def profile_hash(profile: dict) -> str:
    """The SHA-256 of a resolved profile's canonical JSON: the identity a job
    or consult record stores so later runs can tell the launch configuration
    changed (Stage 5 Task 1c)."""
    return _sha256(json.dumps(profile, sort_keys=True, default=str))


# How to fix each required-missing capability: the actionable half of a hold.
_HOLD_FIXES = {
    "superpowers": "point integration_sources.superpowers at its installed directory "
                   "in the profile configuration",
    "ponytail": "point integration_sources.ponytail at its installed directory in the "
                "profile configuration",
    "pi_memory": "point memory_dir at the pi-memory store in the profile configuration",
}


def hold_reasons(profile: dict) -> list:
    """Why a headless manager launch over this profile must hold (Stage 5
    Task 1c): every `required_missing` entry, plus installed trypulacion
    hooks the host would not run (never launch with a required integration
    silently missing). Each message names the exact capability and how to
    fix it; an empty list means the launch may proceed."""
    reasons = []
    host = profile.get("host")
    for entry in profile.get("required_missing") or []:
        if entry == host:
            reasons.append(
                f"{entry}: the manager CLI is {profile.get('host_cli', {}).get('status')} "
                f"— install {entry}-cli or point {entry}_bin at the executable in the "
                "profile configuration, then retry the job")
        else:
            fix = _HOLD_FIXES.get(entry, f"fix the configuration of {entry}")
            reasons.append(f"{entry}: this required integration is missing — {fix}, "
                           "then retry the job")
    hooks = profile.get("hooks") or {}
    if hooks.get("installed") and hooks.get("trusted") is not True:
        reasons.append(
            f"hooks: trypulacion hooks are installed for {host} but not trusted "
            f"({hooks.get('basis')}) — trust them in the host (Codex: open Codex and "
            "run /hooks) or uninstall them with the harness installer, then retry the job")
    return reasons
