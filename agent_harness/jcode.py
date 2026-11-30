"""The optional jcode worker runtime (plan Part B, stage B2).

jcode is selected explicitly or detected when no earlier CLI is installed. This
module owns everything needed to launch one call: strict validation of the
`jcode` profile section, the tested-version pin, the deterministic per-call
`JCODE_HOME`, the harness→jcode tool mapping, the B1 isolation environment and
the pre-flight readiness gate. Answer parsing, trace/activity and session
capture/copying are stage B3 (docs/JCODE_WORKER_NOTES.md).
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import BINARY_RE

#: The only jcode releases qualified for worker calls, pinned like Graphify:
#: jcode updates itself, so an untested build must be refused, not run.
from .compat import COMPATIBILITY

SUPPORTED_JCODE_VERSIONS = COMPATIBILITY[("jcode", "worker")][1]

#: The fixed jcode worker identity: one named provider profile in the per-call
#: config.toml, glm-5.3-flash at max reasoning — separate from the Pi worker
#: (glm-5.3/max) and not configurable per profile.
JCODE_PROVIDER_PROFILE = "zai-harness"
JCODE_WORKER_MODEL = "glm-5.3-flash"
JCODE_EFFORT = "max"

#: The private, fixed environment variable the API key travels under inside a
#: jcode child — exactly as B1's isolation runner measured it. The profile's
#: `api_key_env` only names the SOURCE variable inside the key file; the child
#: variable is fixed, so a configured name can never shadow HOME, JCODE_HOME,
#: PATH or an isolation switch with the key value.
JCODE_CHILD_KEY_ENV = "HARNESS_ZAI_KEY"

#: Documented defaults of the profile's optional `jcode` section (machine
#: state, 2026-10-28): the PATH-resolved binary, the Z.ai key file jcode's own
#: tooling uses, the variable inside it and Pi's zai.json coding endpoint.
DEFAULT_JCODE = {"bin": "jcode",
                 "env_file": "~/.config/jcode/zai.env",
                 "api_key_env": "ZHIPU_API_KEY",
                 "base_url": "https://api.z.ai/api/coding/paas/v4"}

ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
URL_RE = re.compile(r"https?://[^\s\"'\\\x00-\x1f]{1,496}$")


class JcodeSetupError(ValueError):
    """Invalid/missing jcode setup, never account exhaustion or a network retry."""


def parse_jcode(section):
    """Strictly validate the profile's `jcode` section. None (absent) means
    the documented defaults; a present section must carry exactly the four
    known keys with usable values. Malformed input is a configuration error,
    never a silent default — like parse_graphify."""
    if section is None:
        return dict(DEFAULT_JCODE)
    if (not isinstance(section, dict) or set(section) != set(DEFAULT_JCODE) or
            any(not isinstance(value, str) or not value.strip() for value in section.values())):
        raise ValueError('jcode must be null or {"bin", "env_file", "api_key_env", "base_url"} '
                         "with non-empty string values")
    resolved = {key: value.strip() for key, value in section.items()}
    binary = resolved["bin"]
    if not (BINARY_RE.fullmatch(binary) or
            (Path(binary).is_absolute() and not any(ord(ch) < 0x20 or ch in "\"'\\" for ch in binary))):
        # Absolute paths may contain spaces (single argv elements on macOS);
        # only characters that cannot survive argv, TOML strings or profile
        # text are refused.
        raise ValueError("jcode.bin must be a plain executable name or an absolute path "
                         "without control characters, quotes or backslashes")
    if not ENV_NAME_RE.fullmatch(resolved["api_key_env"]):
        raise ValueError("jcode.api_key_env must be a plain environment variable name")
    if not URL_RE.fullmatch(resolved["base_url"]):
        raise ValueError("jcode.base_url must be an http(s) URL without whitespace or quotes")
    if not Path(resolved["env_file"]).expanduser().is_absolute():
        raise ValueError("jcode.env_file must be an absolute path (~ expands)")
    return resolved


def read_api_key(env_file, api_key_env):
    """Return exactly one variable from a KEY=VALUE file, read as text only:
    the file is never sourced, executed or evaluated. `api_key_env` names the
    SOURCE variable inside the file; the caller hands the value to the child
    under the fixed private JCODE_CHILD_KEY_ENV. The value is a secret and
    must never be logged, hashed into artifacts or written to a call spec."""
    path = Path(env_file).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise JcodeSetupError(f"Cannot read the jcode API key file {path}: {exc}") from exc
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        if not separator:
            continue
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if name == api_key_env and value:
            return value
    raise JcodeSetupError(f"{path} does not define {api_key_env}")


def toml_string(value):
    """One TOML basic string, escaped with the standard library only. TOML
    basic strings accept exactly JSON's escape set, so json.dumps is a valid
    escaper: no character of the value can end the string or inject TOML
    syntax (the key name/value pairs below are constants, the escaped field
    is strictly validated besides)."""
    return json.dumps(value)


def config_toml(base_url):
    """The per-call JCODE_HOME/config.toml: exactly the zai-harness provider
    profile measured in B1 (docs/JCODE_WORKER_NOTES.md §0) and nothing else —
    glm-5.3-flash with reasoning at max and thinking enabled, one provider, no
    other models, no MCP. The key is read from the fixed private child
    variable JCODE_CHILD_KEY_ENV, never from a profile-configured name.
    Deterministic: the same settings always produce byte-identical output and
    one stable hash, and the API key itself is never in the file."""
    return (f"[providers.{JCODE_PROVIDER_PROFILE}]\n"
            'type = "openai-compatible"\n'
            f"base_url = {toml_string(base_url)}\n"
            f"api_key_env = {toml_string(JCODE_CHILD_KEY_ENV)}\n"
            "supports_reasoning_effort = true\n"
            'extra_body = { thinking = { type = "enabled" } }\n'
            "\n"
            f"[[providers.{JCODE_PROVIDER_PROFILE}.models]]\n"
            f"id = {toml_string(JCODE_WORKER_MODEL)}\n"
            "reasoning = true\n"
            f'reasoning_effort = "{JCODE_EFFORT}"\n')


def jcode_home_dir(scratch):
    """The per-call isolated JCODE_HOME, inside the call's scratch."""
    return Path(scratch) / "jcode-home"


def prepare_jcode_home(scratch, settings):
    """Write the pinned config.toml into the call's isolated JCODE_HOME and
    return (home, sha256-of-config.toml). Nothing else is placed there: no
    mcp.json, no skills (stage B4), no overlay."""
    home = jcode_home_dir(scratch)
    home.mkdir(parents=True, exist_ok=True)
    text = config_toml(settings["base_url"])
    (home / "config.toml").write_text(text, encoding="utf-8")
    return home, hashlib.sha256(text.encode("utf-8")).hexdigest()


def ensure_pinned_jcode_home(pinned):
    """Validate the worker-writable config without repairing or following links."""
    home = Path(pinned["home"])
    path = home / "config.toml"
    if not home.is_absolute() or home.resolve() != home or home.is_symlink() or path.is_symlink():
        raise JcodeSetupError("the pinned jcode home/config path changed or is symlinked; start a fresh call")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise JcodeSetupError("the pinned jcode config is missing or unreadable; start a fresh call") from exc
    expected = config_toml(pinned["settings"]["base_url"]).encode()
    if data != expected or hashlib.sha256(data).hexdigest() != pinned["config_hash"]:
        raise JcodeSetupError("the pinned jcode config changed; start a fresh call")
    return home


#: Which jcode tool each harness worker tool becomes. Only these five jcode
#: tools are ever admitted; find/ls both go to agentgrep's file-discovery mode
#: (B1 §2: query required unless narrowed by path/glob/type). apply_patch is
#: deliberately excluded — edit covers the contract atomically.
JCODE_TOOL_MAP = {"read": "read", "write": "write", "edit": "edit", "bash": "bash",
                  "grep": "agentgrep", "find": "agentgrep", "ls": "agentgrep"}


def jcode_tool_map(tools):
    """Map harness tools onto jcode's allow-list, in order, deduplicated.
    Review tools (read,grep,find,ls) become exactly read,agentgrep. Tools the
    mapping does not know (the Pi-only memory/mcp/graph tools) map to nothing;
    an empty result must disable the base tools entirely."""
    mapped = []
    for tool in tools:
        name = JCODE_TOOL_MAP.get(tool)
        if name and name not in mapped:
            mapped.append(name)
    return mapped


#: The behaviour switches measured in B1 (§0): telemetry, auto-update, hooks,
#: browser and Claude-MCP import stay off for workers, and the optional
#: subsystems (memory, swarm, gateway, ambient) are disabled. Note the two
#: shapes: JCODE_NO_* / JCODE_*_DISABLED take "1", JCODE_*_ENABLED take "0".
JCODE_ISOLATION = {"JCODE_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1", "JCODE_NO_AUTO_UPDATE": "1",
                   "JCODE_HOOKS_DISABLED": "1", "JCODE_NON_INTERACTIVE": "1", "JCODE_MEMORY_ENABLED": "0",
                   "JCODE_SWARM_ENABLED": "0", "JCODE_NO_BROWSER": "1", "JCODE_GATEWAY_ENABLED": "0",
                   "JCODE_AMBIENT_ENABLED": "0", "JCODE_DISABLE_CLAUDE_MCP": "1"}


def jcode_environment(scratch, api_key, base):
    """The launch environment of one jcode child, on top of the scrubbed
    `base`: a scratch HOME/XDG/Codex/Claude state tree (as measured in B1's
    isolation runner), the per-call JCODE_HOME, JCODE_RUNTIME_DIR and TMPDIR,
    the B1 isolation switches, localhost no-proxy (this machine's system proxy
    must not capture the offline fake server) and the API key under the fixed
    private JCODE_CHILD_KEY_ENV. Every inherited JCODE_* switch is removed
    first: this environment is the only source of jcode switches, and the
    isolation switches and home paths never depend on the configured key
    variable name. Every inherited PI_MEMORY_* memory variable is removed the
    same way: jcode has no memory extension, so nothing of the controller
    shell's Pi memory store location may reach the child."""
    scratch = Path(scratch)
    home = jcode_home_dir(scratch)
    for directory in (home, scratch / "jcode-runtime", scratch / "tmp",
                      scratch / "home" / ".cache", scratch / "home" / ".local" / "share",
                      scratch / "xdg", scratch / "codex", scratch / "claude"):
        directory.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in base.items()
           if not key.startswith(("JCODE_", "PI_MEMORY_"))}
    env.update({
        "JCODE_HOME": str(home),
        "JCODE_RUNTIME_DIR": str(scratch / "jcode-runtime"),
        "TMPDIR": str(scratch / "tmp"),
        "HOME": str(scratch / "home"),
        "XDG_CONFIG_HOME": str(scratch / "xdg"),
        "XDG_CACHE_HOME": str(scratch / "home/.cache"),
        "XDG_DATA_HOME": str(scratch / "home/.local/share"),
        "CODEX_HOME": str(scratch / "codex"),
        "CLAUDE_CONFIG_DIR": str(scratch / "claude"),
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        JCODE_CHILD_KEY_ENV: api_key,
        **JCODE_ISOLATION,
    })
    return env


def inherited_jcode_switches(environ=None):
    """Names of JCODE_* variables a caller tried to inject. Any of them is
    refused: the harness pins its own switches and an inherited one could
    re-enable telemetry, updates, the gateway or other unmeasured behaviour."""
    return sorted(key for key in (environ if environ is not None else os.environ)
                  if key.startswith("JCODE_"))


def resolve_jcode_bin(settings):
    """The jcode executable, resolved to the real tested file: an absolute
    profile path as-is, else the first match on PATH; symlinks (such as
    ~/.local/bin/jcode → ~/.jcode/builds/versions/<v>/jcode) are resolved so a
    call pins the exact executable it qualified. Retargeting the symlink after
    start cannot switch an in-flight or resumed call. None when the binary
    does not exist."""
    binary = settings["bin"]
    if Path(binary).is_absolute():
        found = binary if os.access(binary, os.X_OK) and Path(binary).is_file() else None
    else:
        found = shutil.which(binary)
    return Path(found).resolve() if found else None


def jcode_version(binary, timeout=20):
    """The installed jcode's semver, from `jcode version --json` (never a model
    call). Raises ValueError when the tool cannot report a usable version."""
    try:
        result = subprocess.run([str(binary), "version", "--json"], capture_output=True,
                                text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"could not run `{binary} version --json`: {exc}") from exc
    if result.returncode != 0:
        raise ValueError(f"`jcode version --json` exited with code {result.returncode}")
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError("`jcode version --json` printed no JSON object") from exc
    semver = report.get("semver") if isinstance(report, dict) else None
    if not isinstance(semver, str) or not semver.strip():
        raise ValueError("the jcode version report has no semver field")
    return semver.strip()


def jcode_launch_info(settings):
    """Pre-flight readiness for one jcode call, checked before anything is
    snapshotted or spawned. Returns {"ok": True, "bin", "version", "settings"}
    or a needs_setup result naming exactly what the manager has to resolve.
    `bin` is the resolved real executable (symlinks followed), ready to pin in
    the call spec."""
    binary = resolve_jcode_bin(settings)
    if not binary:
        return {"status": "needs_setup",
                "reason": f"jcode binary not found: {settings['bin']}",
                "next": "Install jcode 0.99.1, or point the profile's jcode.bin at it"}
    try:
        version = jcode_version(binary)
    except ValueError as exc:
        return {"status": "needs_setup", "reason": f"jcode version check failed: {exc}",
                "next": "Check the jcode installation (`jcode version --json`)"}
    if version not in SUPPORTED_JCODE_VERSIONS:
        return {"status": "needs_setup",
                "reason": f"jcode {version} is not a tested worker version "
                          f"(tested: {', '.join(SUPPORTED_JCODE_VERSIONS)})",
                "next": f"Pin jcode {' or '.join(SUPPORTED_JCODE_VERSIONS)}, or qualify the new version first"}
    key_file = Path(settings["env_file"]).expanduser()
    if not key_file.is_file():
        return {"status": "needs_setup", "reason": f"jcode API key file is missing: {key_file}",
                "next": f"Create it defining {settings['api_key_env']}, or fix the profile's jcode.env_file"}
    try:
        read_api_key(key_file, settings["api_key_env"])
    except JcodeSetupError as exc:
        return {"status": "needs_setup", "reason": str(exc),
                "next": f"Define {settings['api_key_env']} in {key_file}"}
    return {"ok": True, "bin": str(binary), "version": version, "settings": settings}
