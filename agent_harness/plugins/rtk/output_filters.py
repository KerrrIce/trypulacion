#!/usr/bin/env python3
"""Filter Pi worker command output through RTK without losing evidence.

Stage 5 Task 6a, worker side. Two entry points own the contract:

- :func:`record_output` records one executed command's evidence: the original
  command, exit code and timeout flag verbatim, the raw artifact path, its
  sha256 and byte size.
- :func:`filter_worker_output` derives the displayed text. It always begins
  with a one-line header carrying the real exit code / timeout and the raw
  path, so no filter can make a failed command look passed. A supported
  command runs ``rtk pipe -f NAME`` on the raw artifact (never the command
  itself — it is never re-run); on filter failure the displayed text falls
  back to a bounded raw tail plus the retrieval path.

Evidence discipline:

- the raw artifact is the complete stdout+stderr of the one execution, stored
  as a regular file in the call's scratch (``<scratch>/outputs/<n>.txt``);
- RTK's own state (its gain/history database under ``$HOME/Library``) is kept
  inside the call scratch by pointing the filter subprocess's HOME and TMPDIR
  there;
- controller acceptance checks and review packages never pass through this
  module: they do not run through Pi's bash tool, and the check environment
  carries none of the helper variables;
- a command that is already an ``rtk ...`` invocation (the user's global
  ``~/.pi/agent/extensions/rtk.ts`` rewrites bash commands on ``tool_call``,
  and version-2 Pi worker calls leave extension discovery on) is passed
  through unchanged — no double filtering.

The Pi extension leaf ``plugins/rtk/resources/rtk_extension.ts`` writes the raw artifact
and calls this module's CLI (``python output_filters.py filter``) with one
JSON request on stdin; see the spec for the division of labour.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

__all__ = ["DEFAULT_RTK_BIN", "MIN_RTK_VERSION", "RTK_BIN_ENV", "RTK_SCRATCH_ENV",
           "RTK_PROBE_ENV", "RTK_PROBE_CACHE_NAME", "PROBE_SCRIPT", "OUTPUTS_DIR", "MANIFEST_NAME",
           "TAIL_BYTES", "parse_rtk_version",
           "resolve_rtk_bin", "rtk_version", "qualify_rtk", "probe_cache_path",
           "probe_passes", "read_probe_cache", "write_probe_cache", "run_extension_probe",
           "extension_probe", "record_output",
           "select_filter", "filter_worker_output", "filter_request", "read_manifest",
           "digest_lines", "worker_launch_env", "main"]

#: The environment variable naming the per-call scratch the leaf writes its
#: artifacts into is core contract (:data:`agent_harness.contract.RTK_SCRATCH_ENV`,
#: with the one shared launch helper) so the worker launcher sets it from a
#: recorded manifest even while this plugin is disabled (item 6c). The
#: re-export below is LAZY because this module is byte-copied into
#: integration bundles as the pinned helper and executed there as a
#: standalone script, where no package-relative import can resolve at module
#: scope — the names resolve only when something imports this module as
#: part of the package (the agent_harness.output_filters alias).
def __getattr__(name):
    # Lazy re-export of the core contract (item 6c) so this module still
    # runs as the pinned standalone helper inside an integration bundle,
    # where no package-relative import can resolve.
    if name in ("RTK_SCRATCH_ENV", "worker_launch_env"):
        from ...contract import RTK_SCRATCH_ENV, worker_launch_env
        return {"RTK_SCRATCH_ENV": RTK_SCRATCH_ENV,
                "worker_launch_env": worker_launch_env}[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

#: The binary name probed on PATH when no override is given.
DEFAULT_RTK_BIN = "rtk"
#: The environment variable naming the rtk binary for both qualification and
#: the filter subprocess (tests point it at a deterministic fake).
RTK_BIN_ENV = "AGENT_MANAGER_RTK_BIN"
#: The first rtk release with the ``pipe`` filters this module relies on.
MIN_RTK_VERSION = (1, 1, 0)
#: Raw artifacts live in ``<scratch>/outputs/<n>.txt``; the manifest beside
#: them is the accounting source for the call digest.
OUTPUTS_DIR = "outputs"
MANIFEST_NAME = "manifest.jsonl"
#: The bounded raw tail shown when a filter fails (last 4 KiB).
TAIL_BYTES = 4096
#: The default wall-clock bound for one ``rtk pipe`` run.
FILTER_TIMEOUT_SECONDS = 60
#: The version probe bound.
VERSION_TIMEOUT_SECONDS = 10
#: RTK's state directory name inside the call scratch (HOME for the filter
#: subprocess, so its gain/history database stays in scratch).
RTK_HOME_NAME = "rtk-home"
#: Outputs at or below this size pass through without invoking rtk: a filter
#: cannot shrink them meaningfully and the subprocess costs more than it saves.
SMALL_OUTPUT_BYTES = 1024
#: JSON-output detection never parses more than this many bytes.
JSON_SNIFF_BYTES = 256 * 1024

#: The environment variable overriding the extension probe's result for this
#: process ("pass"/"fail"): tests and an explicit operator choice. Consulted
#: BEFORE the cache, so it always wins.
RTK_PROBE_ENV = "AGENT_MANAGER_RTK_PROBE"
#: The extension-API capture-point probe script (Stage 5: moved from
#: tests/fixtures so production enablement runs the same qualification).
PROBE_SCRIPT = Path(__file__).parent / "resources" / "rtk_probe.mjs"
#: The cached probe result's file name, stored beside the configured scratch
#: dir (``<scratch parent>/rtk-probe.json``) so every harness component —
#: enablement in ``integrations.prepare``, the manager profile line — consults
#: ONE machine-level result.
RTK_PROBE_CACHE_NAME = "rtk-probe.json"
#: The bound for one whole probe run (it drives real bash tool calls).
PROBE_TIMEOUT_SECONDS = 120

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_HEADER_PREFIX = "agent-manager:"
_TIMEOUT_MARKER_RE = re.compile(r"Command timed out after \d+ seconds?")
_EXIT_MARKER_RE = re.compile(r"Command exited with code (-?\d+)")

#: The command -> RTK filter table (RTK 1.1.0's real ``rtk pipe`` filter names,
#: listed by ``rtk pipe -f nonexistent`` / ``rtk methods list``). Only single
#: head commands map; everything else passes through.
FILTER_TABLE = {
    "pytest": "pytest",
    "grep": "grep",
    "egrep": "grep",
    "fgrep": "grep",
    "rg": "rg",
    "find": "find",
    "fd": "fd",
    "git-log": "git-log",
    "git-status": "git-status",
    "mypy": "mypy",
    "ruff": "ruff-check",
    "cargo": "cargo-test",
    "go": "go-test",
    "ctest": "ctest",
    "tsc": "tsc",
    "vitest": "vitest",
    "sqlfluff": "sqlfluff-lint",
    "prettier": "prettier",
}

#: The exact `git log` argument tokens that still map to the git-log filter.
_GIT_LOG_ONELINE_TOKENS = frozenset({"--oneline", "--pretty=oneline", "--format=oneline"})

#: Head commands whose output is machine-readable or a patch: filtering could
#: corrupt them, so they are skipped with a reason.
_SKIP_HEADS = {
    "git": {"diff", "show", "format-patch", "diff-tree"},
    "diff": {"-u", "--unified", "-U"},
}
_SKIP_FLAGS = ("--json", "--porcelain", "-z", "--json=", "--porcelain=")
#: Shell operators that make a command multi-command: no single filter
#: applies, so the whole line passes through. A background `&` is detected
#: by token equality: the `\b&\b` alternative never matched a standalone `&`
#: (both its neighbours are non-word characters) while it did match an `&`
#: inside a word like 'a&b', which is not an operator at all.
_OPERATOR_RE = re.compile(r"&&|\|\||[;|<>`]|\$\(")
_MULTILINE_RE = re.compile(r"[\n\r]")


def parse_rtk_version(text: str):
    """``(major, minor, patch)`` parsed from an ``rtk --version`` line."""
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    return tuple(int(part) for part in match.groups("0") if part) or None


def _resolve_rtk(rtk_bin=None) -> str | None:
    if rtk_bin:
        return str(rtk_bin)
    override = os.environ.get(RTK_BIN_ENV)
    if override:
        return override
    from shutil import which
    return which(DEFAULT_RTK_BIN)


def resolve_rtk_bin(rtk_bin=None):
    """The absolute rtk binary path this process would use, or None."""
    binary = _resolve_rtk(rtk_bin)
    return str(Path(binary).resolve()) if binary else None


def rtk_version(rtk_bin=None, timeout=VERSION_TIMEOUT_SECONDS):
    """The installed rtk's version string, or None when it cannot run."""
    binary = _resolve_rtk(rtk_bin)
    if not binary:
        return None
    try:
        result = subprocess.run([binary, "--version"], capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    line = (result.stdout or "").strip().splitlines()
    raw = line[0].strip() if line else ""
    parsed = parse_rtk_version(raw)
    return ".".join(str(part) for part in parsed) if parsed else (raw or None)


def qualify_rtk(rtk_bin=None) -> dict:
    """Whether the rtk binary qualifies for worker output filtering.

    ``{"available", "version", "qualified", "detail"}``: the version parses and
    is at least :data:`MIN_RTK_VERSION`. Never raises; a missing or broken
    binary is a fact, not an error."""
    version = rtk_version(rtk_bin)
    parsed = parse_rtk_version(version or "")
    if version is None:
        return {"available": False, "version": None, "qualified": False,
                "detail": f"no {rtk_bin or DEFAULT_RTK_BIN} binary runs"}
    if parsed is None or len(parsed) < 2:
        return {"available": True, "version": version, "qualified": False,
                "detail": f"unparsable version line {version!r}"}
    if parsed[:2] < MIN_RTK_VERSION[:2]:
        return {"available": True, "version": version, "qualified": False,
                "detail": f"rtk {version} is older than {'.'.join(map(str, MIN_RTK_VERSION))}"}
    return {"available": True, "version": version, "qualified": True,
            "detail": f"rtk {version} qualifies (>= {'.'.join(map(str, MIN_RTK_VERSION))})"}


# -- the extension-API probe (enablement's second gate) ----------------------

def probe_cache_path(cfg=None):
    """The one machine-level probe cache path: beside the configured scratch
    directory (its parent), else beside the default scratch location. Every
    consult — ``integrations.prepare``'s enablement and the manager profile's
    qualification line — reads this one path."""
    scratch = getattr(cfg, "scratch_dir", None) if cfg is not None else None
    if not scratch:
        scratch = _cache_root() / "scratch"
    return Path(scratch).expanduser().parent / RTK_PROBE_CACHE_NAME


def _cache_root():
    """``~/Library/Caches/trypulacion``, or the former ``agent-manager`` folder
    while only it exists — the same rule as agent_harness.paths.cache_root,
    repeated here because this module is shipped alone in the pinned rtk
    bundle (stdlib only, no package imports)."""
    caches = Path.home() / "Library" / "Caches"
    new, legacy = caches / "trypulacion", caches / "agent-manager"
    return legacy if not new.exists() and legacy.exists() else new


def probe_passes(report) -> bool:
    """Whether a ``rtk_probe.mjs`` report proves the capture contract the
    filter depends on (the same contract ``tests/test_rtk_worker.py``'s
    ProbeTests pins on a live run): four cases — a small, a large (past Pi's
    display snapshot), a failing and a timeout command — where every
    non-timeout case reaches a ``tool_result`` handler from a COMPLETE source
    (the large one only through ``full_output_path``/``structured_output``,
    never the truncated content), the failing case carries its exit code and
    is an error, and the timeout case is an error whose only evidence is the
    content text. Never raises; anything else is a failed probe."""
    cases = report.get("cases") if isinstance(report, dict) else None
    if not isinstance(cases, list) or len(cases) < 4:
        return False
    small, large, failing, timeout = cases[:4]
    if not all(isinstance(case, dict) for case in (small, large, failing, timeout)):
        return False
    if small.get("complete_source") not in ("full_output_path", "structured_output", "content"):
        return False
    if large.get("complete_source") not in ("full_output_path", "structured_output") \
            or large.get("content_is_complete") is not False:
        return False
    if failing.get("is_error") is not True or failing.get("exit_code") is None \
            or failing.get("timed_out") is True:
        return False
    if timeout.get("is_error") is not True or timeout.get("timed_out") is not True \
            or timeout.get("complete_source") != "none":
        return False
    return True


def read_probe_cache(path):
    """The cached probe result at `path`, or None when absent/unreadable."""
    try:
        cached = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cached if isinstance(cached, dict) and cached.get("status") in ("pass", "fail") else None


def write_probe_cache(path, result):
    """Persist one probe result; a failure to write never raises (the cache is
    an optimization, the caller already holds the result)."""
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        pass


def run_extension_probe(cache=None, *, node=None, script=None,
                        pi_package=None, timeout=PROBE_TIMEOUT_SECONDS) -> dict:
    """Run the extension-API capture-point probe once and cache its result.

    ``node`` (default: the first ``node`` on PATH) executes ``script``
    (default: the harness resource ``rtk_probe.mjs``, which loads the
    installed Pi package with a scripted local model — no provider, no
    network, an isolated temp agentDir). ``pi_package`` (default: the package
    directory providers.resolve_pi_package resolves for the installed Pi —
    BOTH layouts, s5-pi-managed-install; an explicit value pins it for tests)
    reaches the script as AGENT_MANAGER_PI_PACKAGE; the script has no
    default install path. The report is judged by :func:`probe_passes`;
    a pass or a FAIL is cached at ``cache`` (a failure is sticky, never
    re-probed away by a later consult), a probe that cannot even run is
    ``not_run`` and caches nothing. Never raises."""
    from shutil import which
    binary = node or which("node")
    probe = Path(script) if script else PROBE_SCRIPT
    pi_version = None
    if pi_package is None:
        from ...providers import PiPackageError, resolve_pi_package
        try:
            resolved = resolve_pi_package()
            pi_package, pi_version = resolved["package_dir"], resolved["version"]
        except PiPackageError as exc:
            return {"status": "not_run",
                    "detail": f"the installed Pi could not be resolved for the extension "
                              f"probe: {exc}",
                    "pi_package": None, "pi_version": None, "ran_at": round(time.time(), 3)}
    if not binary or not probe.is_file():
        return {"status": "not_run",
                "detail": (f"no node binary runs the extension probe"
                           if not binary else f"the probe script is missing: {probe}"),
                "pi_package": None, "pi_version": None, "ran_at": round(time.time(), 3)}
    try:
        result = subprocess.run([str(binary), str(probe)], capture_output=True,
                                text=True, timeout=timeout,
                                env={**os.environ, "AGENT_MANAGER_PI_PACKAGE": str(pi_package)})
    except subprocess.TimeoutExpired:
        outcome = {"status": "fail", "detail": f"the extension probe timed out after {timeout}s",
                   "pi_package": str(pi_package), "pi_version": pi_version,
                   "ran_at": round(time.time(), 3)}
        if cache:
            write_probe_cache(cache, outcome)
        return outcome
    except OSError as exc:
        return {"status": "not_run", "detail": f"the extension probe could not run: {exc}",
                "pi_package": None, "pi_version": pi_version, "ran_at": round(time.time(), 3)}
    if result.returncode != 0:
        outcome = {"status": "fail",
                   "detail": f"the extension probe exited {result.returncode}: "
                             f"{(result.stderr or '').strip()[-300:] or 'no error output'}",
                   "pi_package": str(pi_package), "pi_version": pi_version,
                   "ran_at": round(time.time(), 3)}
    else:
        try:
            report = json.loads(result.stdout)
        except ValueError:
            report = None
        passed = probe_passes(report)
        outcome = {"status": "pass" if passed else "fail",
                   "detail": ("the capture contract holds (complete output reaches a "
                              "tool_result handler)" if passed else
                              "the probe ran but the capture contract does not hold "
                              "on this Pi build"),
                   "pi_package": report.get("pi_package") if isinstance(report, dict) else None,
                   "pi_version": pi_version, "ran_at": round(time.time(), 3)}
    if cache:
        write_probe_cache(cache, outcome)
    return outcome


def extension_probe(cache=None) -> dict:
    """The probe result enablement consults: the explicit ``AGENT_MANAGER_RTK_PROBE``
    override ("pass"/"fail"), else the cached result at ``cache``, else
    ``not_run`` with the command that runs and caches it. Read-only: this never
    launches the probe itself."""
    override = os.environ.get(RTK_PROBE_ENV)
    if override in ("pass", "fail"):
        return {"status": override, "detail": f"{RTK_PROBE_ENV}={override}",
                "pi_package": None, "source": "override"}
    cached = read_probe_cache(cache) if cache else None
    if cached:
        return {**cached, "source": "cache"}
    return {"status": "not_run",
            "detail": "the extension probe has not run; run "
                      "`python3 agent_harness/output_filters.py probe` to qualify and cache it",
            "pi_package": None, "source": None}


# -- recording evidence ------------------------------------------------------

def record_output(raw_path, *, command, exit_code, timed_out) -> dict:
    """Record one executed command's evidence.

    ``raw_path`` is the already-written complete stdout+stderr artifact of the
    ONE execution (``<scratch>/outputs/<n>.txt``); ``command`` is the original
    command verbatim (a list of argv parts or the shell line), with the exit
    code and timeout flag as the executor reported them."""
    path = Path(raw_path)
    data = path.read_bytes()
    return {"command": list(command) if not isinstance(command, str) else [command],
            "exit_code": exit_code, "timed_out": bool(timed_out),
            "raw_path": str(path), "raw_sha256": hashlib.sha256(data).hexdigest(),
            "raw_bytes": len(data)}


def header_line(record) -> str:
    """The one-line header every displayed output begins with: the real exit
    code / timeout and the raw evidence path, so a filter can never make a
    failed command look passed."""
    outcome = ("timed out" if record.get("timed_out")
               else f"exit {record['exit_code']}" if record.get("exit_code") is not None
               else "exit unknown")
    digest = str(record.get("raw_sha256") or "")[:16]
    return (f"{_HEADER_PREFIX} command {outcome}; raw output: {record['raw_path']} "
            f"({record.get('raw_bytes', 0)} bytes, sha256 {digest})")


def _command_text(command) -> str:
    if isinstance(command, str):
        return command
    return " ".join(str(part) for part in command)


def _head_tokens(command_text):
    """The command's leading tokens after VAR=value assignments, or None when
    the line cannot be tokenized (unbalanced quotes): the caller passes
    through rather than guessing."""
    try:
        tokens = shlex.split(command_text, posix=True)
    except ValueError:
        return None
    while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
        tokens = tokens[1:]
    return tokens


def _is_rtk_invocation(command_text: str) -> bool:
    return bool(re.match(r"^\s*rtk\s", command_text)) or command_text.strip() == "rtk"


def select_filter(command) -> dict:
    """The filtering decision for one command.

    ``{"status": "filter", "name": NAME}`` when a single head command maps to
    an RTK filter; ``{"status": "passthrough"}`` when nothing applies
    (multi-command shells, unsupported commands, already-``rtk`` invocations);
    ``{"status": "skipped", "reason": TEXT}`` when filtering could corrupt the
    output (machine-readable flags, patch-producing git/diff commands)."""
    text = _command_text(command)
    if _is_rtk_invocation(text):
        # The user's global rtk.ts Pi extension rewrites bash commands to rtk
        # equivalents on tool_call; never filter one twice.
        return {"status": "passthrough"}
    if _MULTILINE_RE.search(text):
        return {"status": "passthrough"}
    tokens = _head_tokens(text)
    if tokens is None:
        return {"status": "passthrough"}
    # Multi-command shells (a && b, pipes, redirection, subshells, newlines,
    # a background `&`) pass through: no single filter describes the whole
    # line. Detection is deliberately conservative — an operator inside a
    # quoted argument also passes through, which only ever means LESS
    # filtering, never corruption.
    if any(_OPERATOR_RE.search(token) for token in tokens) or "&" in tokens:
        return {"status": "passthrough"}
    if any(token.startswith(flag) or token in _SKIP_FLAGS for token in tokens
           for flag in _SKIP_FLAGS):
        return {"status": "skipped", "reason": "machine-readable output flag"}
    head = Path(tokens[0]).name if "/" in tokens[0] else tokens[0]
    arguments = tokens[1:]
    # `python -m MODULE ...` maps through the module name; only modules with a
    # matching filter run one (python -m unittest has none: passthrough).
    if head in ("python", "python3") or re.fullmatch(r"python3\.\d+", head):
        if arguments[:1] == ["-m"] and len(arguments) > 1:
            head, arguments = arguments[1], arguments[2:]
        else:
            return {"status": "passthrough"}
    for skip_head, markers in _SKIP_HEADS.items():
        if head == skip_head and any(argument in markers for argument in arguments):
            return {"status": "skipped", "reason": f"{head} produces patch/machine output"}
    if head == "git":
        sub = arguments[0] if arguments else ""
        if sub == "log":
            # rtk's git-log filter keeps only the first commit of a non-oneline log (measured).
            if any(token in _GIT_LOG_ONELINE_TOKENS for token in arguments[1:]):
                return {"status": "filter", "name": "git-log"}
            return {"status": "passthrough"}
        if sub == "status":
            return {"status": "filter", "name": "git-status"}
        return {"status": "passthrough"}
    subcommand_required = {"cargo": "test", "go": "test", "ruff": "check", "sqlfluff": "lint"}
    if head in subcommand_required:
        if arguments[:1] != [subcommand_required[head]]:
            return {"status": "passthrough"}
    mapping = FILTER_TABLE.get(head)
    if not mapping:
        return {"status": "passthrough"}
    return {"status": "filter", "name": mapping}


def _rtk_env(record) -> tuple[dict, Path]:
    """The filter subprocess environment with RTK state kept in scratch:
    ``(env, rtk_home)``. HOME points at ``<scratch>/rtk-home`` so the gain /
    history database RTK writes under ``$HOME/Library`` stays inside the
    call's scratch."""
    scratch = Path(record["raw_path"]).parent.parent
    home = scratch / RTK_HOME_NAME
    tmp = scratch / "tmp"
    for directory in (home, tmp):
        directory.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmp)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    return env, home


def _run_rtk(rtk_bin, name, data: bytes, timeout, env=None) -> tuple[bool, str, str]:
    """``(ok, stdout, failure_detail)`` of one ``rtk pipe -f name`` run. The
    subprocess runs with the explicit ``env`` the caller derived (RTK's state
    scoped to the call scratch); the process-global ``os.environ`` is never
    swapped."""
    try:
        result = subprocess.run([str(rtk_bin), "pipe", "-f", name], input=data,
                                capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, "", f"rtk pipe timed out after {timeout}s"
    except OSError as exc:
        return False, "", f"rtk pipe could not run: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        return False, "", f"rtk pipe exited {result.returncode}: {detail[:300]}"
    out = result.stdout.decode("utf-8", errors="replace")
    if data and not out.strip():
        return False, "", "rtk pipe produced empty output for non-empty input"
    return True, out, ""


def _version_cache():
    if not hasattr(_run_rtk, "_versions"):
        _run_rtk._versions = {}
    return _run_rtk._versions


def filter_worker_output(record, filter_name=None, *, skipped=None, rtk_bin=None,
                         timeout_seconds=None) -> dict:
    """Derive the displayed text for one recorded command.

    ``filter_name`` None (or an unsupported command) means ``passthrough``:
    the raw output unchanged apart from the header. ``skipped`` carries the
    reason a command was deliberately left unfiltered (status ``skipped``).
    A named filter runs ``rtk pipe -f NAME`` on the raw artifact — never the
    command — and on failure (non-zero, timeout, empty output for non-empty
    input) shows a bounded raw tail and the retrieval path instead. The
    command is never re-run."""
    header = header_line(record)
    raw = Path(record["raw_path"]).read_bytes()
    raw_text = raw.decode("utf-8", errors="replace")
    result = dict(record)
    if skipped:
        displayed = f"{header}\n{raw_text}"
        result.update(displayed=displayed, displayed_bytes=len(displayed.encode("utf-8")),
                      filter={"name": None, "rtk_version": None, "status": "skipped",
                              "reason": skipped})
        result["status"] = result["filter"]["status"]
        return result
    if not filter_name:
        displayed = f"{header}\n{raw_text}"
        result.update(displayed=displayed, displayed_bytes=len(displayed.encode("utf-8")),
                      filter={"name": None, "rtk_version": None, "status": "passthrough"})
        result["status"] = result["filter"]["status"]
        return result
    binary = _resolve_rtk(rtk_bin)
    if not binary:
        displayed = _failed_display(header, raw, "rtk binary is not available")
        result.update(displayed=displayed, displayed_bytes=len(displayed.encode("utf-8")),
                      filter={"name": filter_name, "rtk_version": None, "status": "failed",
                              "reason": "rtk binary is not available"})
        result["status"] = "failed"
        return result
    env, _home = _rtk_env(record)
    ok, filtered_text, detail = _run_rtk(binary, filter_name, raw,
                                         timeout_seconds or FILTER_TIMEOUT_SECONDS, env=env)
    version = _version_cache().get(str(binary))
    if version is None:
        version = rtk_version(binary)
        _version_cache()[str(binary)] = version
    if ok:
        displayed = f"{header}\n{filtered_text}"
        result.update(displayed=displayed, displayed_bytes=len(displayed.encode("utf-8")),
                      filter={"name": filter_name, "rtk_version": version, "status": "ok"})
        result["status"] = "ok"
        return result
    displayed = _failed_display(header, raw, detail)
    result.update(displayed=displayed, displayed_bytes=len(displayed.encode("utf-8")),
                  filter={"name": filter_name, "rtk_version": version, "status": "failed",
                          "reason": detail})
    result["status"] = "failed"
    return result


def _failed_display(header, raw: bytes, detail) -> str:
    """The never-lose-evidence fallback: header, the filter's failure, the
    bounded raw tail and the retrieval path."""
    tail = raw[-TAIL_BYTES:].decode("utf-8", errors="replace")
    return (f"{header}\n[rtk filter failed: {detail}; showing the raw tail — "
            f"the command was NOT re-run]\n{tail}\n[full raw output: the path in the "
            f"header above]")


# -- the request pipeline (the CLI the extension calls) ----------------------

def write_artifact(scratch, data: bytes):
    """Write the next sequential raw artifact ``<scratch>/outputs/<n>.txt``
    and return its path. Pi executes a worker call's bash tools sequentially,
    so max-index-plus-one allocation is race-free on that path."""
    outputs = Path(scratch) / OUTPUTS_DIR
    outputs.mkdir(parents=True, exist_ok=True)
    next_index = 1
    for existing in outputs.iterdir():
        match = re.fullmatch(r"(\d+)\.txt", existing.name)
        if match:
            next_index = max(next_index, int(match[1]) + 1)
    path = outputs / f"{next_index}.txt"
    path.write_bytes(data)
    return path


def _adopt_or_write_artifact(scratch, offered, data: bytes):
    """The artifact path for one request: the extension's own file when it is
    absolute and carries exactly `data` (same sha256), else a freshly written
    sequential artifact. Adoption never trusts the offered path's NAME — only
    its verified bytes — and a read/compare failure degrades to writing."""
    offered = str(offered) if offered else ""
    if offered:
        candidate = Path(offered)
        # Both sides resolved: a symlinked scratch (the host's TMPDIR is one)
        # must not defeat the containment check.
        if candidate.is_absolute() \
                and candidate.parent.resolve() == (Path(scratch) / OUTPUTS_DIR).resolve():
            digest = hashlib.sha256(data).hexdigest()
            try:
                if hashlib.sha256(candidate.read_bytes()).hexdigest() == digest:
                    return candidate
            except OSError:
                pass
    return write_artifact(scratch, data)


def _looks_like_json(data: bytes) -> bool:
    if not data or len(data) > JSON_SNIFF_BYTES:
        return False
    text = data.decode("utf-8", errors="replace").lstrip()
    if not text or text[0] not in "{[":
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def filter_request(request: dict) -> dict:
    """One full filtering request, as the extension submits it.

    ``{"scratch", "command", "exit_code", "timed_out", "raw_output",
    "source", "rtk_bin" (optional)}``: write the raw artifact, record it,
    decide the filter (with the output's own shape — JSON output is skipped
    even for a filterable command), run it and append the accounting record to
    the manifest. Raises ValueError on an invalid request."""
    if not isinstance(request, dict):
        raise ValueError("request must be a JSON object")
    scratch = Path(request.get("scratch") or "")
    command = request.get("command")
    if not str(scratch).strip() or not scratch.is_absolute():
        raise ValueError("request needs an absolute scratch path")
    if not command or not isinstance(command, (str, list)):
        raise ValueError("request needs the original command")
    raw_output = request.get("raw_output")
    if not isinstance(raw_output, str):
        raise ValueError("request needs the raw output text")
    exit_code = request.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        raise ValueError("exit_code must be an integer or null")
    timed_out = request.get("timed_out") is True
    data = raw_output.encode("utf-8")
    # The extension leaf writes the raw artifact itself before calling the
    # helper (the helper-failure safety net: the evidence exists even when
    # the helper cannot run). ADOPT that exact file when it is usable —
    # absolute and byte-identical (same sha256) — so one execution leaves ONE
    # artifact and every raw-path identifier (manifest, header, structured
    # mirror) names the same copy; anything else falls back to writing it.
    raw_path = _adopt_or_write_artifact(scratch, request.get("raw_path"), data)
    record = record_output(raw_path, command=command, exit_code=exit_code, timed_out=timed_out)
    decision = select_filter(command)
    rtk_bin = request.get("rtk_bin")
    if decision["status"] == "filter" and _looks_like_json(data):
        decision = {"status": "skipped", "reason": "output parses as JSON"}
    if decision["status"] == "filter" and len(data) <= SMALL_OUTPUT_BYTES:
        decision = {"status": "passthrough"}
    if decision["status"] == "filter":
        result = filter_worker_output(record, decision["name"], rtk_bin=rtk_bin)
    else:
        result = filter_worker_output(record, None,
                                      skipped=decision.get("reason"), rtk_bin=rtk_bin)
    _append_manifest(scratch, {**result, "source": request.get("source"),
                               "recorded_at": round(time.time(), 3)})
    return result


def _append_manifest(scratch, record: dict) -> None:
    entry = {key: record.get(key) for key in
             ("command", "exit_code", "timed_out", "raw_path", "raw_sha256", "raw_bytes",
              "displayed_bytes", "filter", "source", "recorded_at")}
    entry["status"] = (record.get("filter") or {}).get("status")
    manifest = Path(scratch) / OUTPUTS_DIR / MANIFEST_NAME
    with manifest.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def read_manifest(scratch) -> list:
    """The call's filter manifest records (may be empty)."""
    manifest = Path(scratch) / OUTPUTS_DIR / MANIFEST_NAME
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def digest_lines(scratch, call_id=None) -> list:
    """The call-digest accounting: raw vs displayed BYTES for filtered
    commands (byte counts only; no token claims). One line, or none without a
    manifest. The line carries its source reference `[call <id>]` (Stage 5
    Task 6b) so an indexed snippet still names the call it accounts for."""
    records = read_manifest(scratch)
    if not records:
        return []
    filtered = [record for record in records
                if (record.get("filter") or {}).get("status") in ("ok", "failed")]
    raw_bytes = sum(record.get("raw_bytes") or 0 for record in filtered)
    displayed_bytes = sum(record.get("displayed_bytes") or 0 for record in filtered)
    skipped = sum(1 for record in records if (record.get("filter") or {}).get("status") == "skipped")
    passthrough = sum(1 for record in records
                      if (record.get("filter") or {}).get("status") == "passthrough")
    failed = sum(1 for record in records if (record.get("filter") or {}).get("status") == "failed")
    line = (f"worker output filter: {len(records)} commands recorded; "
            f"{len(filtered)} filtered ({failed} filter failure"
            f"{'s' if failed != 1 else ''}, raw {raw_bytes} bytes -> "
            f"displayed {displayed_bytes} bytes); {passthrough} passthrough, {skipped} skipped"
            + (f" [call {call_id}]" if call_id else ""))
    return [line]


def main(argv=None) -> int:
    """The CLI the Pi extension calls: ``python output_filters.py filter``
    reads one JSON request on stdin and prints the result JSON on stdout.
    ``python output_filters.py probe`` runs the extension-API capture-point
    probe once and caches its result beside the scratch dir (or ``--cache``),
    exiting 0 only on a pass — the command that turns auto enablement on."""
    import sys
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["probe"]:
        cache, node, script, pi_package = probe_cache_path(), None, None, None
        rest = arguments[1:]
        for index, option in enumerate(rest):
            if option == "--cache" and index + 1 < len(rest):
                cache = Path(rest[index + 1])
            elif option == "--node" and index + 1 < len(rest):
                node = rest[index + 1]
            elif option == "--script" and index + 1 < len(rest):
                script = rest[index + 1]
            elif option == "--pi-package" and index + 1 < len(rest):
                pi_package = rest[index + 1]
        result = run_extension_probe(cache, node=node, script=script, pi_package=pi_package)
        print(json.dumps(result))
        return 0 if result["status"] == "pass" else 1
    if arguments[:1] != ["filter"]:
        print(json.dumps({"error": "usage: output_filters.py filter (JSON request on stdin)"}))
        return 2
    try:
        request = json.loads(__import__("sys").stdin.read())
    except ValueError as exc:
        print(json.dumps({"error": f"invalid JSON request: {exc}"}))
        return 2
    try:
        result = filter_request(request)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except Exception as exc:  # never lose the tool result over a helper bug
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
