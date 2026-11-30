"""The Codex CLI runtime adapter (item 8a-2, worker role item 4a-1).

Everything the harness knows about launching a Codex supervisor and reading
its answers, moved byte for byte from ``providers.py`` (the codex branches of
``CLIProviders.command``, ``CLIProviders.manager_command`` and
``CLIProviders.invoke``, ``manager_tool_preflight`` and its feature/permission
tables, the codex branch of ``CLIProviders.quota``) and ``engine.py``
(``quota_window``). ``providers`` and ``engine`` keep the public names as thin
delegations, so callers and recorded jobs are unchanged.

Codex managers run native-confined: the CLI's own permission system enforces
the boundary (a ``permissions.agent_manager`` profile pinned through ``-c``
overrides, never ``--sandbox``, which would override it), which is why
Seatbelt is not used and the launches run anywhere. The manager launch is
one-shot (``exec --ephemeral``): the adapter answers read/answer together in
:meth:`CodexRuntime.read` and refuses resume through the base class.

Since item 4a-1 the same adapter carries the **worker** role: a
``codex exec`` launch with the model and effort of the resolved worker role,
the folder as cwd, the prompt on stdin, the supervisor's permission profile
narrowed to the worker's write set (the same ``Boundary.codex_filesystem``
builder and the same offline user-config preflight), the Codex JSON event
stream pumped into the call log (activity, tool trace, token usage),
:func:`codex_answer` beside ``pi_answer``/``jcode_answer``, and
``codex exec resume <session>`` for fix loops. Worker starts are gated on the
stored boundary-probe result for the installed version
(:data:`PROBE_META_KEY`; ``doctor --sandbox`` writes it — see
``agent_harness/codex_probe.py``).
"""
import json
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ..folder import Folder
from ..integrations import REVIEW_ROLES
from ..sandbox import Boundary, child_env, host_private_paths, quote
from .base import (ACTIVITY_INTERVAL, ProviderError, Runtime, error_from, jsonl,
                   save_json, stop_process, target_of)
from .pi import REPAIR_READ_TOOLS

__all__ = ["DISABLED", "MANAGER_DISABLED", "MANAGER_DISABLED_FEATURES",
           "MANAGER_FEATURE_PINS", "PINNED_MANAGER_DISABLED", "EXECUTION_BACKEND",
           "PROBE_META_KEY", "CODEX_SESSION_ID_RE", "codex_version",
           "CodexRuntime", "manager_surface_overrides", "manager_tool_preflight",
           "quota_window", "codex_answer", "copy_codex_stream", "worker_command",
           "worker_filesystem", "worker_tables", "reviewer_tables"]

# Usage greetings run away from any folder, read-only, with execution, delegated
# agents, user integrations and other work tools disabled.
DISABLED = ["shell_tool", "unified_exec", "multi_agent", "multi_agent_v2", "apps", "plugins",
            "hooks", "browser_use", "computer_use", "in_app_browser", "image_generation",
            "code_mode", "code_mode_host", "artifact", "goals", "view_image", "memories"]
# Stage 5 Task 1c (option A): a headless manager loads the same integrations as
# the user's interactive host, so only the features the harness rules forbid
# stay disabled — each with its one-line reason. Everything that carries user
# integrations (plugins, hooks, apps, memories) and the execution surface
# (shell_tool, unified_exec, code_mode_host) stays enabled.
MANAGER_DISABLED_FEATURES = {
    "multi_agent": "no native subagents from inside a harness job",
    "multi_agent_v2": "no native subagents from inside a harness job",
    "browser_use": "a manager works through its shell and file tools only",
    "computer_use": "a manager works through its shell and file tools only",
    "in_app_browser": "a manager works through its shell and file tools only",
    "image_generation": "outside the manager's tool contract",
    "artifact": "outside the manager's tool contract",
    "goals": "the harness, not the host, records progress",
    "view_image": "the manager reads images as files",
    "code_mode": "the qualified execution backend is code_mode_host",
}
MANAGER_DISABLED = list(MANAGER_DISABLED_FEATURES)
# The execution surface the parity launch depends on, pinned through -c so a
# user config.toml [features] table cannot disable it. Codex documents -c as
# overriding "a configuration value that would otherwise be loaded from
# ~/.codex/config.toml" and --enable/--disable as -c features.<name>=
# equivalents; measured on codex-cli 0.166.0 (docs/SANDBOX_NOTES.md).
MANAGER_FEATURE_PINS = ("shell_tool", "unified_exec", "code_mode_host")
# Jobs recorded before Task 1c recorded no profile version; they keep the
# fully suppressed launch they were pinned to (user config, rules, MCP
# servers, plugins, hooks, apps and memories all off).
PINNED_MANAGER_DISABLED = [feature for feature in DISABLED
                           if feature not in ("shell_tool", "unified_exec", "code_mode_host")]

# The sandbox-mode policy probe (Stage 5 Task 1c correction round): the
# manager measured on codex-cli 0.166.0 (2026-11-06, offline, temp CODEX_HOME)
# that `codex debug prompt-input` renders the model-visible policy, reporting
# a config `sandbox_mode = "danger-full-access"` verbatim, and that the
# manager's -c `default_permissions="agent_manager"` override neutralizes it
# (the CLI then reports `workspace-write`, derived from the named profile).
# The preflight re-proves that before every Codex manager launch under its own
# isolated hostile config and refuses when the config's sandbox_mode would win.
SANDBOX_MODE_PROBE_CONFIG = 'sandbox_mode = "danger-full-access"\napproval_policy = "on-request"\n'
# A representative permissions.<name>.filesystem table for the probe. It must
# exist (measured: `default_permissions` without any filesystem table makes
# the CLI's sandbox helper fail), but its content cannot change the verdict —
# the -c default_permissions key decides it — so the preflight, which has no
# job boundary, uses this fixed one.
PROBE_PERMISSIONS_TABLE = ('permissions.agent_manager.filesystem='
                           '{":root"="read", ":workspace_roots"={"."="write", ".git"="write", '
                           '".git/hooks"="read", ".git/config"="read"}}')

# The execution backend a Codex manager needs for tool calls, and the offline
# metadata probes that qualify it (plan Task 3). `codex --version` and
# `codex features list` only; never a model call, account refresh or login.
EXECUTION_BACKEND = "code_mode_host"
PREFLIGHT_TIMEOUT_SECONDS = 30
CODEX_VERSION_RE = re.compile(r"codex-cli\s+v?(\S+)", re.I)
FEATURE_ROW_RE = re.compile(r"(\S+)\s+(\S+)\s+(true|false)\s*$")


def manager_surface_overrides():
    """The parity launch's -c/--disable override keys for the preflight's
    sandbox-mode policy probe: the permission pins, the forbidden-feature set
    and the execution-feature pins, in the launch's own spelling. The one
    boundary-dependent -c (the filesystem table) is represented by
    PROBE_PERMISSIONS_TABLE; see there for why its content does not matter."""
    overrides = ["-c", 'approval_policy="never"', "-c", 'default_permissions="agent_manager"',
                 "-c", PROBE_PERMISSIONS_TABLE,
                 "-c", "permissions.agent_manager.network.enabled=true"]
    for feature in MANAGER_DISABLED:
        overrides.extend(["--disable", feature])
    for feature in MANAGER_FEATURE_PINS:
        overrides.extend(["-c", f"features.{feature}=true"])
    overrides.extend(["-c", 'web_search="disabled"'])
    return overrides


def greeting_command(cfg, model, effort, cwd, output, schema):
    """The tool-free usage greeting (the codex branch of
    ``CLIProviders.command``, unchanged): read-only sandbox, every work tool
    and user surface disabled, the answer in --output-last-message."""
    cmd = [cfg.codex_bin, "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
           *(["--model", model] if model else []), *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
           "-c", 'approval_policy="never"', "--sandbox", "read-only",
           "--json", "--color", "never", "--cd", str(cwd), "--output-last-message", str(output)]
    # A greeting needs no tools at all.
    for feature in DISABLED:
        cmd.extend(["--disable", feature])
    cmd.extend(["-c", 'web_search="disabled"'])
    if schema:
        cmd.extend(["--output-schema", str(schema)])
    cmd.append("-")
    return cmd


def manager_command(cfg, model, effort, boundary, output, schema, profile,
                    parity=True, mcp_servers=()):
    """A Codex manager the user chose, working in its job's folder inside the
    native permission profile verified in docs/SANDBOX_NOTES.md (the codex
    branch of ``CLIProviders.manager_command``, unchanged): a permission
    profile, never --sandbox (that flag would override it). `parity=True`
    (Stage 5 Task 1c, option A) launches with full configuration parity — the
    user's configuration, rules and MCP servers load exactly as in an
    interactive session, running with the user's own permissions, and the
    features the harness rules forbid are disabled (MANAGER_DISABLED_FEATURES
    names each reason); the execution surface is pinned through -c so the
    user's config cannot disable it. `parity=False` is the pinned fully
    suppressed launch jobs recorded before Task 1c keep."""
    # A permission profile, never --sandbox: that flag would override it.
    cmd = [cfg.codex_bin, "exec", "--ephemeral",
           *(["--model", model] if model else []), *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
           "-c", 'approval_policy="never"',
           "--cd", str(boundary.folder), "-c", 'default_permissions="agent_manager"',
           "-c", f"permissions.agent_manager.filesystem={boundary.codex_filesystem()}",
           "-c", "permissions.agent_manager.network.enabled=true",
           "--json", "--color", "never", "--output-last-message", str(output)]
    if not parity:
        cmd[2:2] = ["--ignore-user-config", "--ignore-rules"]
    for feature in (MANAGER_DISABLED if parity else PINNED_MANAGER_DISABLED):
        cmd.extend(["--disable", feature])
    if parity:
        # The execution surface must survive the user's own config now
        # that it loads: -c beats config.toml (see MANAGER_FEATURE_PINS).
        for feature in MANAGER_FEATURE_PINS:
            cmd.extend(["-c", f"features.{feature}=true"])
    cmd.extend(["-c", 'web_search="disabled"'])
    if schema:
        cmd.extend(["--output-schema", str(schema)])
    cmd.append("-")
    return cmd


def manager_tool_preflight(cfg, store, surface_overrides=manager_surface_overrides):
    """Offline launch metadata for a Codex manager (moved from
    ``CLIProviders.manager_tool_preflight``, unchanged): `ready`, the CLI
    `version`, the `execution_backend` the manager launch relies on and an
    actionable `reason` whenever it is not ready. Metadata only: the CLI is
    asked for `--version`, an effective `features list` and a
    `debug prompt-input` sandbox-policy rendering under the manager's own
    overrides, never a model call, credentials or an account refresh.
    `features list` accepts the manager's feature overrides but not
    exec-only isolation flags, so both probes run with a task-specific
    CODEX_HOME and cwd under controller storage (no global
    HOME/CODEX_HOME reassignment); the policy probe additionally plants a
    hostile config.toml (sandbox_mode = danger-full-access) in that home so
    the launch's -c overrides must prove they neutralize it, exactly as
    measured on codex-cli 0.166.0, and the preflight removes only the
    scratch it created. `surface_overrides` is the policy probe's -c set —
    a parameter so the façade's delegation stays patchable."""
    result = {"ready": False, "version": None, "execution_backend": None, "reason": ""}
    resolved = shutil.which(cfg.codex_bin)
    if not resolved:
        result["reason"] = (f"codex binary not found: {cfg.codex_bin!r}. Install "
                            "codex-cli, or point codex_bin at the executable in the "
                            "profile configuration, before launching a Codex manager.")
        return result
    scratch = Path(tempfile.mkdtemp(prefix="preflight-", dir=store.root))
    env = child_env({"CODEX_HOME": str(scratch / "home")})
    try:
        (scratch / "home").mkdir()
        version = subprocess.run([resolved, "--version"], cwd=scratch, env=env,
                                 capture_output=True, text=True,
                                 timeout=PREFLIGHT_TIMEOUT_SECONDS)
        if version.returncode or not version.stdout.strip():
            result["reason"] = ("codex --version failed (exit "
                                f"{version.returncode}): "
                                f"{(version.stderr or version.stdout).strip()[-500:] or 'no output'}")
            return result
        found = CODEX_VERSION_RE.search(version.stdout)
        if not found:
            result["reason"] = ("Unrecognised codex --version output: "
                                f"{version.stdout.strip()[:200]!r}; the harness qualifies "
                                f"{EXECUTION_BACKEND} on known codex-cli builds only")
            return result
        result["version"] = found[1]
        listing = [resolved, "features", "list"]
        for feature in MANAGER_DISABLED:
            listing.extend(["--disable", feature])
        features = subprocess.run(listing, cwd=scratch, env=env, capture_output=True,
                                  text=True, timeout=PREFLIGHT_TIMEOUT_SECONDS)
        if features.returncode:
            result["reason"] = ("codex features list failed (exit "
                                f"{features.returncode}): "
                                f"{features.stderr.strip()[-500:] or features.stdout.strip()[-500:]}")
            return result
        rows = {}
        for line in features.stdout.splitlines():
            match = FEATURE_ROW_RE.match(line.strip())
            if match:
                rows[match[1]] = match[3] == "true"
        if not rows:
            result["reason"] = ("Undecodable codex features list output: "
                                f"{features.stdout.strip()[:200]!r}; cannot confirm "
                                f"{EXECUTION_BACKEND} on this CLI")
            return result
        if EXECUTION_BACKEND not in rows:
            result["reason"] = (f"codex-cli {result['version']} does not expose the "
                                f"{EXECUTION_BACKEND} execution backend (absent from its "
                                "features listing); upgrade codex-cli to a build that "
                                "provides it before launching a Codex manager")
            return result
        if not rows[EXECUTION_BACKEND]:
            result["reason"] = (f"The {EXECUTION_BACKEND} execution backend is not enabled "
                                f"on codex-cli {result['version']} under the manager's "
                                "feature overrides; fix the Codex CLI configuration so "
                                "the manager keeps its execution host")
            return result
        # The sandbox-mode guard (correction round): under an isolated
        # hostile config the launch's own -c overrides must neutralize a
        # config sandbox_mode. `debug prompt-input` renders the
        # model-visible policy offline (metadata only, no model call);
        # a danger-full-access report means the boundary the launch
        # promises is not the one the CLI would enforce.
        (scratch / "home" / "config.toml").write_text(SANDBOX_MODE_PROBE_CONFIG)
        policy = subprocess.run([resolved, "debug", "prompt-input", *surface_overrides()],
                                cwd=scratch, env=env, capture_output=True, text=True,
                                timeout=PREFLIGHT_TIMEOUT_SECONDS)
        if policy.returncode or not policy.stdout.strip():
            result["reason"] = ("codex debug prompt-input failed (exit "
                                f"{policy.returncode}): "
                                f"{(policy.stderr or policy.stdout).strip()[-500:] or 'no output'}; "
                                "cannot confirm the manager's permission overrides beat "
                                "the user's config")
            return result
        if "danger-full-access" not in policy.stdout and "`sandbox_mode`" not in policy.stdout:
            result["reason"] = ("Undecodable codex debug prompt-input output: "
                                f"{policy.stdout.strip()[:200]!r}; cannot confirm a config "
                                "sandbox_mode is neutralized on this CLI")
            return result
        if "danger-full-access" in policy.stdout:
            result["reason"] = ("A config sandbox_mode=danger-full-access is not "
                                "neutralized by the manager's -c overrides on codex-cli "
                                f"{result['version']}; refusing to launch a manager whose "
                                "boundary the CLI would not enforce. Upgrade codex-cli or "
                                "clear sandbox_mode from the Codex configuration")
            return result
        return {"ready": True, "version": result["version"],
                "execution_backend": EXECUTION_BACKEND, "reason": ""}
    except subprocess.TimeoutExpired:
        result["reason"] = (f"codex metadata probe timed out after "
                            f"{PREFLIGHT_TIMEOUT_SECONDS}s; inspect the codex binary at "
                            f"{resolved!r} before launching a Codex manager")
        return result
    except OSError as exc:
        result["reason"] = f"codex metadata probe could not run: {exc}"
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def read(providers, raw, err, returncode, role, output, call_dir):
    """Parse one recorded Codex run (the codex branch of
    ``CLIProviders.invoke``, unchanged): any error or turn.failed event fails
    the call (classified, so a quota body rides along), a usage greeting that
    used a work tool is rejected, and the answer is the --output-last-message
    file the CLI wrote."""
    events, _, _ = jsonl(raw)
    errors = [e for e in events if e.get("type") in ("error", "turn.failed")]
    if returncode or errors:
        raise error_from(json.dumps(errors) + err, timezone=providers.cfg.timezone)
    if role == "quota_probe":
        prohibited = {"command_execution", "file_change", "mcp_tool_call", "web_search", "collab_tool_call"}
        if any(e.get("item", {}).get("type") in prohibited for e in events):
            raise ProviderError("A usage greeting used a work tool; response rejected. Inspect call audit.")
    return output.read_text() if output.exists() else ""


def quota(cfg, store):
    """Read official ChatGPT quota metadata using app-server JSON-RPC (the
    codex branch of ``CLIProviders.quota``, unchanged): initialize, then one
    `account/rateLimits/read` request; a server-initiated request is answered
    with a read-only refusal, never honoured."""
    log = store.root / "quota-stderr.log"
    with log.open("a") as err:
        proc = subprocess.Popen([cfg.codex_bin, "app-server", "--stdio"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                text=True, start_new_session=True)
        messages = queue.Queue()

        def read_stream():
            for line in proc.stdout:
                try:
                    messages.put(json.loads(line))
                except ValueError:
                    pass
            messages.put(None)

        thread = threading.Thread(target=read_stream, daemon=True)
        thread.start()
        deadline = time.monotonic() + 25

        def send(obj):
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        def request(ident, method, params=None):
            send({"id": ident, "method": method, "params": params or {}})
            while True:
                try:
                    item = messages.get(timeout=max(0.01, deadline - time.monotonic()))
                except queue.Empty as exc:
                    raise ProviderError("Account quota lookup timed out") from exc
                if item is None:
                    raise ProviderError(f"Codex app-server exited; see {log}")
                if item.get("id") == ident and "method" not in item:
                    if "error" in item:
                        raise ProviderError(str(item["error"]))
                    return item["result"]
                if "id" in item and "method" in item:
                    send({"id": item["id"], "error": {"code": -32601, "message": "Read-only quota client"}})
                if time.monotonic() >= deadline:
                    raise ProviderError("Account quota lookup timed out")

        try:
            request(1, "initialize", {"clientInfo": {"name": "agent-manager", "version": "0.7.1"}})
            send({"method": "initialized", "params": {}})
            return request(2, "account/rateLimits/read")
        finally:
            stop_process(proc)
            proc.stdin.close()
            thread.join(timeout=2)
            proc.stdout.close()


def quota_window(raw, limit_id, now):
    """(reset, blocked) out of the app-server's rate-limit read (moved from
    ``engine.py``, unchanged): the earliest window reset, or the reset of any
    window already at 100 percent."""
    groups = raw.get("rateLimitsByLimitId") or {}
    limits = groups.get(limit_id)
    if limits is None:
        legacy = raw.get("rateLimits", {})
        if legacy.get("limitId") in (None, limit_id):
            limits = legacy
        else:
            return None, None
    windows = [limits.get(k) for k in ("primary", "secondary")]
    windows = [w for w in windows if isinstance(w, dict) and isinstance(w.get("resetsAt"), (int, float)) and w["resetsAt"] > now]
    next_reset = min((w["resetsAt"] for w in windows), default=None)
    blocked = max((w["resetsAt"] for w in windows if w.get("usedPercent", 0) >= 100), default=None)
    return blocked or next_reset, blocked


def quota_state(raw, cfg, now):
    """The normalized (reset, blocked) window of one quota read (the codex
    half of engine's provider_state, unchanged)."""
    return quota_window(raw, cfg.quota_limit_id, now)


# -- the worker role (item 4a-1) --------------------------------------------

#: Where the offline boundary probe's result lives (``store.set_meta``): the
#: gate in :meth:`CodexRuntime.preflight` refuses a worker start unless a
#: passing result exists for the *installed* codex-cli version.
PROBE_META_KEY = "codex_worker_probe"
REVIEWER_PROBE_META_KEY = "codex_reviewer_probe"

#: A Codex session id as the controller accepts one for `exec resume`: one
#: plain token (the id is untrusted recorded output, validated before it can
#: ride in argv).
CODEX_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def codex_answer(raw, err, returncode, timezone=None):
    """Strict parsing of one recorded Codex worker run (item 4a-1, beside
    ``pi_answer``/``jcode_answer``). Success needs a final ``turn.completed``
    and the last ``agent_message`` item's text is the answer (earlier turns
    are prelude, exactly like jcode's final assistant turn), with one
    enclosing ```json fence normalized as the other readers do. Any ``error``
    or ``turn.failed`` event, or a nonzero exit, is classified through
    :func:`error_from` — drained with a reset epoch when Codex reports one,
    transient for transport failures — and judged only from what the CLI
    itself reported (the error events and stderr), never from the
    conversation, which may discuss limits of its own."""
    events, unreadable, count = jsonl(raw)
    torn = [number for number in unreadable if number < count]
    if torn:
        # A killed or crashed codex stops mid-write, so only the last line may be torn.
        raise ProviderError(f"Unreadable codex output at line {torn[0]} of {count}")
    errors = [event for event in events if event.get("type") in ("error", "turn.failed")]
    if returncode or errors:
        reported = []
        for event in errors:
            detail = event.get("message")
            if not isinstance(detail, str) and isinstance(event.get("error"), dict):
                detail = event["error"].get("message")
            if not isinstance(detail, str):
                detail = json.dumps(event)
            reported.append(detail)
        if err.strip():
            reported.append(err.strip()[-2000:])
        if not reported:
            raise ProviderError(f"codex exited with code {returncode} without reporting an error",
                                transient=True)
        raise error_from("\n".join(dict.fromkeys(reported)), timezone=timezone)
    if not any(event.get("type") == "turn.completed" for event in events):
        # A torn or killed run: the worktree is checkpointed, so a transient
        # retry resumes the stage instead of accepting the partial text.
        raise ProviderError(f"codex stopped before its final turn.completed (exit code {returncode}): "
                            + (err.strip()[-1000:] or "no error output"), transient=True)
    messages = [event.get("item") for event in events
                if event.get("type") == "item.completed"
                and isinstance(event.get("item"), dict)
                and event["item"].get("type") == "agent_message"]
    answer = (messages[-1].get("text") if messages else "")
    answer = answer.strip() if isinstance(answer, str) else ""
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", answer, re.S)
    answer = fenced[1].strip() if fenced else answer
    if not answer:
        raise ProviderError("codex finished with an empty answer")
    return answer


def copy_codex_stream(src, dst, activity, on_session=None):
    """Copy the Codex worker's ndjson to the call log verbatim while keeping
    `activity` current (item 4a-1's read): a tool runs from its
    ``item.started`` to its ``item.completed`` (command executions and file
    changes both, so a hung tool shows as long-running exactly like the Pi
    and jcode pumps), the run's session id is recorded the moment
    ``thread.started`` reports it (a run killed right after keeps a resumable
    session on record), and the last ``turn.completed`` token usage is kept
    beside the running tools."""
    running, saved, session_done, usage = {}, 0.0, False, None
    for line in src:
        now = time.time()
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        kind = event.get("type") if isinstance(event, dict) else None
        item = event.get("item") if isinstance(event, dict) and isinstance(event.get("item"), dict) else {}
        if kind == "thread.started" and not session_done:
            session_done = True
            if on_session:
                on_session(event.get("thread_id"))
        elif kind == "item.started":
            running[item.get("id")] = {"id": item.get("id"), "tool": item.get("type"),
                                       "target": target_of(item), "started_at": now}
        elif kind == "item.completed":
            running.pop(item.get("id"), None)
        elif kind in ("turn.completed", "turn.failed"):
            running.clear()
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
        if kind in ("thread.started", "item.started", "item.completed",
                    "turn.completed", "turn.failed") or now - saved >= ACTIVITY_INTERVAL:
            save_json(activity, {"running": list(running.values()),
                                 "last_output_at": now, **({"usage": usage} if usage else {})})
            saved = now
        dst.write(line)
        dst.flush()


def worker_filesystem(write_roots, protected_dirs=(), protected_files=()):
    """A narrowed Codex permission table: everything readable, exactly
    `write_roots` writable (no workspace entry), the protected paths
    read-only and the host-private folders unreachable — the same entry
    vocabulary :meth:`Boundary.codex_filesystem` uses, for the report repair
    whose write set is the call's scratch alone."""
    entries = [('":root"', '"read"')]
    entries += [(quote(path), '"write"') for path in write_roots]
    entries += [(quote(path), '"read"') for path in (*protected_dirs, *protected_files)]
    entries += [(quote(path), '"none"') for path in host_private_paths()]
    return "{" + ", ".join(f"{key}={value}" for key, value in entries) + "}"


def worker_tables(folder, scratch, grants=(), extra_protected_dirs=()):
    """(wide, repair): the Codex worker's two native permission tables. The
    wide table reuses the existing profile builder — :meth:`Boundary.
    codex_filesystem` over the worker's write set (the folder as the
    workspace, the call scratch and the approved grants) with ``.git/hooks``,
    ``.git/config``, the project's ``.trypulacion`` (and former ``.agent-manager``) files and the harness
    runtime read-only — and the repair table narrows the writes to the
    scratch alone, exactly as the seatbelt repair profile does."""
    folder = Folder(folder)
    hooks, files = folder.protected()
    protected_dirs = [*hooks, *extra_protected_dirs]
    wide = Boundary(folder.path, scratch, [Path(path) for path in grants],
                    protected_dirs, files).codex_filesystem()
    repair = worker_filesystem([scratch], protected_dirs, files)
    return wide, repair


def reviewer_tables(folder, scratch, extra_protected_dirs=()):
    """(read_only, repair): a Codex reviewer's two native permission tables
    (item 4b-5) — the read-only reviewer boundary: everything readable, the
    call's scratch alone writable, the protected paths read-only and the
    host-private folders unreachable. A reviewer on this runtime keeps no
    memory store (the Pi extension does not exist here), so nothing else is
    writable — the same write set the seatbelt reviewer profile narrows to.
    The repair table is that same write set, so a reviewer's report repair
    replays it unchanged."""
    folder = Folder(folder)
    hooks, files = folder.protected()
    read_only = worker_filesystem([scratch], [*hooks, *extra_protected_dirs], files)
    return read_only, read_only


def codex_version(resolved, timeout=PREFLIGHT_TIMEOUT_SECONDS):
    """The installed codex CLI's version, or ``(None, reason)`` when it
    cannot be read — the ONE reader the worker start gate and the boundary
    probe share (review f6257f67cae6): a ``--version`` run, metadata only,
    never a model call or a credential read."""
    try:
        result = subprocess.run([resolved, "--version"], capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"codex --version could not run: {exc}"
    found = CODEX_VERSION_RE.search(result.stdout)
    if result.returncode or not found:
        detail = (result.stdout or result.stderr).strip()[:200] or f"exit {result.returncode}"
        return None, f"unrecognised codex --version output: {detail!r}"
    return found[1], None


def worker_command(cfg, model, effort, cwd, filesystem, session=None, extra_overrides=()):
    """The Codex worker launch argv (item 4a-1): ``codex exec`` with ``--json``,
    the model and effort of the resolved worker role, the folder as cwd and
    the prompt on stdin (the trailing ``-``). The confinement is the
    supervisor's own permission profile narrowed through the same ``-c``
    overrides the manager pins (never ``--sandbox``); the launch runs without
    the user's configuration, rules, plugins and memories (a worker is not
    the user's interactive agent) while the execution surface stays enabled —
    the pinned-manager feature set. `session` continues a recorded
    conversation (``codex exec resume <session>``); `extra_overrides` carry
    additional ``-c`` pins (the offline boundary probe's scripted model
    provider)."""
    # The real `exec resume` subcommand takes neither --cd nor --color
    # (codex 0.166 refuses them after `resume`): on a resume they go before it.
    cmd = [cfg.codex_bin, "exec",
           *(["--cd", str(cwd), "--color", "never", "resume", session] if session else []),
           "--ignore-user-config", "--ignore-rules",
           *(["--model", model] if model else []), *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
           "-c", 'approval_policy="never"',
           *([] if session else ["--cd", str(cwd)]),
           "-c", 'default_permissions="agent_manager"',
           "-c", f"permissions.agent_manager.filesystem={filesystem}",
           "-c", "permissions.agent_manager.network.enabled=true",
           "--json", *([] if session else ["--color", "never"])]
    for feature in PINNED_MANAGER_DISABLED:
        cmd.extend(["--disable", feature])
    cmd.extend(["-c", 'web_search="disabled"'])
    cmd.extend(extra_overrides)
    cmd.append("-")
    return cmd


class CodexRuntime(Runtime):
    """The Codex CLI runtime: the natively-confined supervisor (manager role)
    and, since item 4a-1, the worker role — a ``codex exec`` worker launch
    under the same permission-profile mechanism narrowed to the worker's
    write set, its ndjson event stream, :func:`codex_answer` and
    ``exec resume`` fix loops, gated on the stored boundary-probe result for
    the installed CLI version."""

    name = "codex"
    confinement = "native"
    roles = ("manager", "worker", "reviewer")
    supports = {"structured_output": True, "resume": True, "usage": True,
                "drained": True, "memory_extension": False, "empty_tool_selection": False}
    #: The tools a report-only repair may keep (read/search only: codex has
    #: none of the Pi memory tools).
    repair_tool_baseline = REPAIR_READ_TOOLS
    #: The role-prompt paragraph naming this runtime's tool surface: the
    #: CLI's own shell and file tools under the native permission profile,
    #: and the Pi-only plugins that do not exist here.
    worker_prompt_note = ("\nWorker runtime: codex (Codex CLI), model and effort from the assignment. "
                          "Tool surface: the CLI's own shell and file-change tools, confined by the "
                          "harness's permission profile to the folder, the scratch and the approved "
                          "grants; the granted_tools list is advisory. This runtime has no "
                          "remember/recall, mcp or graph_query tools.")
    #: A fallback review (item 4b-5) writes only its scratch (reviewer_tables).
    reviewer_writable_note = "Only your scratch is writable. "
    #: The account whose quota metadata this runtime's calls record.
    quota_provider = "codex"

    def worker_prompt(self, spec):
        """The codex worker's prompt addition (item 4a correction): the
        bundled Ponytail baseline first — the CLI loads no extensions, so the
        governance baseline the other runtimes inject through their own
        surfaces rides in the prompt — followed by the tool-surface note. The
        baseline is the manifest's pinned ``pony_prompt`` file, hash-verified
        at start; one that cannot be read fails the call rather than
        silently dropping it."""
        pony = (spec.get("integrations") or {}).get("pony_prompt")
        if not pony:
            return self.worker_prompt_note
        return Path(pony).read_text(encoding="utf-8") + self.worker_prompt_note

    # -- 1. launch ---------------------------------------------------------

    def greeting(self, cfg, effort, cwd, output, schema, model):
        """The tool-free usage greeting argv."""
        return greeting_command(cfg, model, effort, cwd, output, schema)

    def launch(self, providers, spec, tools, session, profile, report_only=False):
        """The worker launch — the base class's worker question with its
        explicit signature (the granted tool names and the seatbelt profile
        path are advisory here: the CLI carries its own tool surface and
        confines itself natively through the pinned permission tables)."""
        return self.worker_launch(providers, spec, session, report_only=report_only)

    def manager_launch(self, cfg, model, effort, boundary, output, schema, profile,
                       parity=True, mcp_servers=()):
        """The manager launch — the manager counterpart, byte for byte the
        historic argv (the two roles answer two named methods since item 4a
        gave this adapter the worker role)."""
        return manager_command(cfg, model, effort, boundary, output, schema, profile,
                               parity=parity, mcp_servers=mcp_servers)

    def launch_profile(self, profile, boundary):
        """Codex confines itself; the harness writes no profile."""

    def launch_gate(self, cfg, store, surface_overrides=None):
        """The readiness gate before a Codex manager launch (Task 3): qualify
        the installed execution backend before the model launches. Missing or
        unknown metadata is a hard configuration error; there is no fallback
        provider or model. `surface_overrides` is the policy probe's -c set —
        the façade passes its own module-level function so the historic patch
        point keeps working for this gate too."""
        found = manager_tool_preflight(cfg, store,
                                       surface_overrides or manager_surface_overrides)
        if not found["ready"]:
            raise ProviderError(
                "Refusing to launch the codex manager: its execution backend "
                f"is not ready ({found['reason']}). Fix the Codex CLI "
                "installation or configuration and retry; this harness has "
                "no manager fallback.")
        return found

    def tool_preflight(self, cfg, store, surface_overrides=manager_surface_overrides):
        """The raw metadata probe behind ``CLIProviders.manager_tool_preflight``
        (the dict, without the launch refusal ``preflight`` adds)."""
        return manager_tool_preflight(cfg, store, surface_overrides)

    # -- the worker role (item 4a-1) ----------------------------------------

    def preflight(self, cfg, effort=None, store=None, *, reviewer=False):
        """The worker readiness gate: resolve the installed CLI, read its
        version, and refuse (needs_setup) unless a passing boundary-probe
        result is stored for exactly that version — the probe proves the
        native confinement holds (one allowed write inside, one refused
        write outside) before any worker launch. Returns None when the gate
        opens; the model and effort come from the resolved worker role."""
        role = "reviewer" if reviewer else "worker"
        resolved = shutil.which(cfg.codex_bin)
        if not resolved:
            return {"status": "needs_setup",
                    "reason": f"codex binary not found: {cfg.codex_bin!r}. Install "
                              "codex-cli, or point codex_bin at the executable, before "
                              f"running a Codex {role}",
                    "next": f"Install codex-cli and retry; the Codex {role} runtime "
                            "launches the CLI itself"}
        version, version_error = codex_version(resolved)
        if version is None:
            return {"status": "needs_setup",
                    "reason": version_error,
                    "next": f"Inspect the codex binary at {resolved!r} before running "
                            f"a Codex {role}"}
        key = REVIEWER_PROBE_META_KEY if reviewer else PROBE_META_KEY
        probe = (store.meta(key) if store is not None else None) or {}
        if not (probe.get("ok") and probe.get("version") == version):
            return {"status": "needs_setup", "version": version,
                    "reason": f"No passing Codex {role} boundary probe is stored for "
                              f"codex-cli {version}; the {role} start is refused until "
                              "the confinement is proven for the installed version",
                    "next": f"Run `doctor --sandbox --runtime codex` (it runs the Codex {role} "
                            "boundary probe offline, whatever the profile selected) and fix what "
                            "it reports"}
        return None

    def reviewer_preflight(self, cfg, effort=None, store=None):
        return self.preflight(cfg, effort, store=store, reviewer=True)

    def pin_spec(self, spec, scratch, setup, resolved, integrations, workers=None):
        """Pin the worker's native permission tables into the call spec: the
        wide table (folder, scratch, approved grants writable) and the
        report-repair table (the scratch alone), computed once at start under
        the repository lock so resumes and repairs replay the recorded
        boundary byte for byte. A reviewer's wide table is the read-only one
        (item 4b-5): a codex reviewer — a fallback review included — may
        write nothing but its own scratch, exactly like the seatbelt reviewer
        profile."""
        extra = workers.runtimes(Folder(spec["folder"]).root) if workers is not None else []
        if isinstance(resolved, dict) and resolved.get("role") in REVIEW_ROLES:
            wide, repair = reviewer_tables(spec["folder"], scratch, extra_protected_dirs=extra)
        else:
            wide, repair = worker_tables(spec["folder"], scratch, spec.get("writable_paths", ()),
                                         extra_protected_dirs=extra)
        spec["codex"] = {"filesystem": wide, "cwd": str(Folder(spec["folder"]).path),
                         "repair_filesystem": repair}

    def worker_launch(self, providers, spec, session, report_only=False):
        """The worker launch behind :meth:`launch`: the pinned native tables
        from the call spec and the same offline user-config preflight the
        manager runs (the -c permission pins must beat a hostile config
        before any model call)."""
        found = manager_tool_preflight(providers.cfg, providers.store)
        if not found["ready"]:
            raise ProviderError(
                "Refusing to launch the codex worker: its execution backend "
                f"is not ready ({found['reason']}). Fix the Codex CLI "
                "installation or configuration and retry.")
        pinned = spec.get("codex") or {}
        table = "repair_filesystem" if report_only else "filesystem"
        if not pinned.get(table):
            raise ProviderError(f"The call spec pins no codex permission table ({table}); "
                                "the call was recorded before item 4a")
        return worker_command(providers.cfg, spec["model"], spec["effort"], spec["folder"],
                              pinned[table], session=session)

    # -- 3./4. read and answer ----------------------------------------------

    def read(self, proc, out, activity, on_session=None):
        """The worker stream pump (the base class's worker question): every
        event once, activity from the item pair events, the session id from
        thread.started, the token usage from turn.completed."""
        pump = threading.Thread(target=copy_codex_stream, daemon=True,
                                args=(proc.stdout, out, activity, on_session))
        pump.start()
        return pump

    def manager_read(self, providers, raw, err, returncode, role, output, call_dir):
        """The manager's parse of one recorded run (the manager counterpart
        of the read question): any error or turn.failed event fails the call
        (classified, so a quota body rides along), a usage greeting that used
        a work tool is rejected, and the answer is the --output-last-message
        file the CLI wrote."""
        return read(providers, raw, err, returncode, role, output, call_dir)

    # -- usage -------------------------------------------------------------

    def quota(self, cfg, store):
        """The account's quota metadata (app-server JSON-RPC)."""
        return quota(cfg, store)

    def quota_state(self, raw, cfg, now):
        """The normalized (reset, blocked) window of one quota read."""
        return quota_state(raw, cfg, now)

    # -- the worker's five questions (item 4a-1) -----------------------------

    def prompt_argv(self, cmd, prompt):
        return cmd  # codex reads the prompt on stdin (the trailing "-"), never in argv.

    def start(self, cmd, cwd, err, env):
        return subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=err, text=True, env=env, start_new_session=True)

    def send_prompt(self, proc, prompt):
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    def state_roots(self, roots, folder, scratch, grants, integration, report_only):
        """Codex keeps its own state (config, auth, sessions) in its own
        CODEX_HOME, outside the harness's control and governed by the CLI
        itself: the caller's generic roots stand for the seatbelt profile the
        stage checks use; the worker's write set travels in the native
        permission table, not a root list."""
        return ([scratch] if report_only else roots), [], []

    def answer(self, raw, err, returncode, model, timezone=None):
        """The worker answer reader (see :func:`codex_answer`); the manager
        answers inside :meth:`read`."""
        return codex_answer(raw, err, returncode, timezone=timezone)

    def session_dir(self, scratch):
        """Codex keeps its sessions in its own CODEX_HOME; there is no
        harness-side session directory under the call's scratch."""
        raise ValueError("the codex runtime keeps no session directory under the call scratch")

    def session_file(self, workers, call_id, scratch):
        """The session id the stream's thread.started recorded (the
        `exec resume` token), validated as one plain token."""
        sid = workers.recorded_session_id(call_id)
        return sid if isinstance(sid, str) and CODEX_SESSION_ID_RE.fullmatch(sid) else None

    def resume(self, workers, spec, scratch, record):
        """The `exec resume` session argument continuing `record`, or None
        for a fresh conversation. Codex sessions live in its own CODEX_HOME,
        so the recorded id is all the harness carries."""
        if not record:
            return None
        sid = record.get("session")
        if not (isinstance(sid, str) and CODEX_SESSION_ID_RE.fullmatch(sid)):
            raise ProviderError(f"The resumed call's codex session is unusable: {sid!r}")
        return sid

    def continue_session(self, saved):
        """A transient retry continues the recorded session id in-process."""
        return saved

    def normalize_resume_tools(self, tools):
        """An empty selection has no codex meaning (unlike jcode's
        --disable-base-tools): keep the Pi behaviour."""
        return None if tools == [] else tools

    def verify_resume(self, spec, cfg):
        """Codex resumes need no per-runtime revalidation: sessions live in
        the CLI's own store and the launch gate re-proves the CLI."""

    def resumed_tools(self, requested, integration, target_stage):
        """A codex integration adds no memory/mcp surface; the manager's
        choice is exactly what runs."""
        return requested

    def launch_env(self, spec, scratch, env):
        """Codex needs its own account, config and session store: the child
        environment stands (only the harness's own variables were added)."""
        return env
