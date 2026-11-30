"""The Claude Code runtime adapter (item 8a-2, worker/reviewer roles 8c-1).

Everything the harness knows about launching a Claude supervisor and reading
its answers, moved byte for byte from ``providers.py`` (the claude branches of
``CLIProviders.command``, ``CLIProviders.manager_command`` and
``CLIProviders.invoke``, ``record_claude_events``, the claude branch of
``CLIProviders.quota``) and ``engine.py`` (the claude half of the quota-state
normalisation). ``providers`` and ``engine`` keep the public names as thin
delegations, so callers and recorded jobs are unchanged.

Claude managers run seatbelt-confined (the harness wraps the process in
``sandbox-exec``); the greeting launch runs without a wrapper, exactly as
before. The manager launch is one-shot (``--print``,
``--no-session-persistence``): the adapter answers read/answer together in
:meth:`ClaudeRuntime.read` and refuses resume through the base class.

Since item 8c-1 the same adapter carries the **worker** and **reviewer**
roles: a ``claude -p`` launch with ``--output-format stream-json --verbose``
(the CLI only streams that pair), the model and effort of the resolved role,
the folder as cwd, the prompt on stdin and sessions persisted for
``--resume <session>`` fix loops, confined by the same Seatbelt wrapper with
the worker's write set (the CLI's own ``--restricted`` mode follows it
through ``--add-dir``), MCP servers and user settings suppressed exactly as
the manager launch isolates them, its stream-json events pumped into the
call log (activity from the tool_use/tool_result pairs, the session id from
the init event, token usage from the result event) and the result event's
text through :func:`claude_answer`. Worker and reviewer starts are gated on
the stored boundary-probe result for the installed version
(:data:`CLAUDE_PROBE_META_KEY`; ``doctor --sandbox --runtime claude`` writes
it — see ``agent_harness/claude_probe.py``).
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ..integrations import REVIEW_ROLES
from ..sandbox import SANDBOX_EXEC, config_dir_conflict
from .base import (ACTIVITY_INTERVAL, ProviderError, Runtime, error_from, jsonl,
                   save_json, target_of)
from .pi import REPAIR_READ_TOOLS

__all__ = ["MANAGER_TOOLS", "MANAGER_SETTINGS", "CLAUDE_PROBE_META_KEY",
           "CLAUDE_SESSION_ID_RE", "CLAUDE_TOOL_MAP", "ClaudeRuntime",
           "claude_answer", "claude_config_dir", "claude_protected_paths",
           "claude_tools", "claude_version", "copy_claude_stream", "manager_settings",
           "record_claude_events", "worker_command"]

MANAGER_TOOLS = "Read,Edit,Write,Glob,Grep,Bash"
# Claude's own sandbox stays off: its network filter passes only allowlisted HTTP(S)
# and it cannot nest inside the Seatbelt profile that confines the whole process.
# --restricted keeps the file tools in the working directories; Bash may run.
MANAGER_SETTINGS = json.dumps({"sandbox": {"enabled": False}, "permissions": {"allow": ["Bash"]}})


def manager_settings(mcp_servers=()):
    """The --settings payload for a parity (option A) Claude manager launch.

    `--tools` cannot admit MCP tools: claude 2.1.318's --help says it selects
    "from the built-in set", and with --permission-prompts none anything that
    would prompt is denied, so each server the user configured gets one allow
    rule — the narrowest admission that covers exactly the configured servers.
    Allow-rule globs are valid only after a literal `mcp__<server>__` prefix
    (verified offline in the installed CLI), so there is no blanket wildcard;
    names that could not be a rule are skipped rather than widened.
    """
    allow = ["Bash", *(f"mcp__{name}__*" for name in sorted(set(mcp_servers))
                       if re.fullmatch(r"[A-Za-z0-9_-]+", name))]
    return json.dumps({"sandbox": {"enabled": False}, "permissions": {"allow": allow}})


def greeting_command(cfg, model, effort, cwd, output, schema):
    """The tool-free usage greeting (the claude branch of
    ``CLIProviders.command``, unchanged): stream-json output, every MCP
    surface suppressed, no tools and no prompts."""
    cmd = [cfg.claude_bin, "--print", *(["--model", model] if model else []),
           *(["--effort", effort] if effort else []), "--output-format", "stream-json", "--verbose", "--no-session-persistence",
           "--restricted", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--tools", "", "--permission-mode", "acceptEdits", "--permission-prompts", "none",
           "--system-prompt", "Reply with exactly: hello. Do not use tools."]
    if schema:
        cmd.extend(["--json-schema", schema.read_text()])
    return cmd


def manager_command(cfg, model, effort, boundary, output, schema, profile,
                    parity=True, mcp_servers=()):
    """A Claude manager the user chose, working in its job's folder inside the
    Seatbelt profile verified in docs/SANDBOX_NOTES.md (the claude branch of
    ``CLIProviders.manager_command``, unchanged). `parity=True` (Stage 5 Task
    1c, option A) launches with the user's MCP configuration loaded and
    exactly the configured servers admitted; `parity=False` is the pinned
    fully suppressed launch jobs recorded before Task 1c keep."""
    cmd = [SANDBOX_EXEC, "-f", str(profile), cfg.claude_bin, "--print", *(["--model", model] if model else []),
           *(["--effort", effort] if effort else []), "--output-format", "stream-json", "--verbose", "--no-session-persistence",
           "--restricted", "--tools", MANAGER_TOOLS]
    if not parity:
        cmd.extend(["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'])
    cmd.extend(["--permission-mode", "acceptEdits", "--permission-prompts", "none",
                "--settings", manager_settings(mcp_servers) if parity else MANAGER_SETTINGS])
    for root in boundary.roots[1:]:
        cmd.extend(["--add-dir", str(root)])
    if schema:
        cmd.extend(["--json-schema", schema.read_text()])
    return cmd


def record_claude_events(store, messages):
    """Read the rate-limit windows out of a Claude stream and record them as
    the account's quota metadata (moved from
    ``CLIProviders.record_claude_events``, unchanged). Returns the recorded
    value (or None when no future reset was reported) and whether a request
    was rejected."""
    now = time.time()
    infos = [message.get("rate_limit_info", {}) for message in messages
             if message.get("type") == "rate_limit_event"]
    rejected = any(info.get("status") == "rejected" for info in infos)
    resets, blocked_resets = [], []
    for info in infos:
        direct_reset = info.get("resetsAt")
        if type(direct_reset) in (int, float) and direct_reset > now:
            resets.append(direct_reset)
            if info.get("status") == "rejected":
                blocked_resets.append(direct_reset)
        for window in (info.get("unifiedWindows") or {}).values():
            if not isinstance(window, dict):
                continue
            reset = window.get("resetsAt")
            if type(reset) not in (int, float) or reset <= now:
                continue
            resets.append(reset)
            # Claude's stream represents utilization as a 0..1 fraction.
            if (window.get("utilization") or 0) >= 1:
                blocked_resets.append(reset)
    if not resets:
        return None, rejected
    next_reset = min(resets)
    blocked = max(blocked_resets, default=None)
    cached = store.meta("quota_claude", {})
    value = {**cached, "reset_at": blocked or next_reset,
             "blocked_until": blocked, "source": "rate_limit_event",
             "observed_at": now}
    store.set_meta("quota_claude", value)
    store.event("quota_refreshed", provider="claude", source="rate_limit_event",
                reset_at=value["reset_at"], blocked_until=blocked)
    return value, rejected


def read(providers, raw, err, returncode, role, output, call_dir):
    """Parse one recorded Claude stream (the claude branch of
    ``CLIProviders.invoke``, unchanged): the final result message answers
    (structured output verbatim, else the result text), the rate-limit events
    record the account's window, and what the boundary refused is kept on the
    façade as evidence for the manager's next call. A failed or rejected call
    is a typed ProviderError with the blocked reset."""
    messages, unreadable, _ = jsonl(raw)
    if unreadable:
        if returncode:
            raise error_from(err + raw, timezone=providers.cfg.timezone)
        raise ProviderError(f"Invalid Claude JSON; see {call_dir}")
    results = [m for m in messages if m.get("type") == "result"]
    result = results[-1] if results else (messages[-1] if len(messages) == 1 else {})
    quota, rejected = record_claude_events(providers.store, messages)
    # What the boundary refused: evidence for the manager's next call.
    providers.last_denials = result.get("permission_denials") or []
    if result.get("is_error") or returncode or rejected:
        failure = error_from(json.dumps(result) + err, timezone=providers.cfg.timezone)
        if rejected:
            failure.exhausted = True
        if failure.exhausted and quota:
            failure.reset_at = quota["blocked_until"] or quota["reset_at"]
        raise failure
    return json.dumps(result["structured_output"]) if "structured_output" in result else result.get("result", "")


def quota(cfg, store):
    """Claude account metadata (the claude branch of ``CLIProviders.quota``,
    unchanged): the configured quota command's JSON, or the cached window a
    rate-limit event already recorded."""
    if not cfg.claude_quota_command:
        cached = store.meta("quota_claude", {})
        if cached.get("reset_at"):
            return {"reset_at": cached["reset_at"],
                    "blocked_until": cached.get("blocked_until")}
        raise ProviderError("Claude greeting did not provide reset metadata; authenticate Claude or configure claude_quota_command")
    result = subprocess.run(cfg.claude_quota_command, capture_output=True, text=True, timeout=25)
    if result.returncode:
        raise ProviderError("Claude quota command failed: " + result.stderr[-1000:])
    return json.loads(result.stdout)


def quota_state(raw, cfg, now):
    """(discovered, blocked) out of a Claude quota read (moved from
    ``engine.provider_state``, unchanged): both are Unix timestamps or null,
    and a reset that is not in the future is refused rather than trusted."""
    discovered, reported = raw.get("reset_at"), raw.get("blocked_until")
    if discovered is not None and (type(discovered) not in (int, float) or discovered <= now):
        raise ValueError("Claude quota command must return a future Unix reset_at")
    if reported is not None and type(reported) not in (int, float):
        raise ValueError("Claude blocked_until must be a Unix timestamp or null")
    return discovered, reported


# -- the worker and reviewer roles (item 8c-1) --------------------------------

#: Where the offline boundary probe's result lives (``store.set_meta``): the
#: gate in :meth:`ClaudeRuntime.preflight` refuses a worker start unless a
#: passing result exists for the *installed* claude CLI version.
CLAUDE_PROBE_META_KEY = "claude_worker_probe"

#: A claude session id as the controller accepts one for ``--resume``: one
#: plain token (the id is untrusted recorded output, validated before it can
#: ride in argv).
CLAUDE_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

#: The claude CLI's version line ("2.1.318 (Claude Code)"): the first
#: semver-shaped token.
CLAUDE_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")

#: The harness's granted tool names mapped onto the CLI's built-in tools
#: (``find`` is Claude's Glob and ``ls`` its LS; the memory/mcp/graph names
#: are Pi extension tools and never reach this map).
CLAUDE_TOOL_MAP = {"read": "Read", "write": "Write", "edit": "Edit", "grep": "Grep",
                   "find": "Glob", "ls": "LS", "bash": "Bash"}

#: Claude config-dir subtrees and files a worker must never write (the
#: AM-013 rule for the CLI's own configuration): everything the user's
#: next unsandboxed session LOADS or RUNS from the config dir — installed
#: plugin code, subagents, slash commands, skills and output styles, the
#: user's settings (settings.local.json can define hooks: arbitrary shell
#: commands on session events), the credentials and the global CLAUDE.md
#: memory injected into every session. Anything planted there would load
#: or run outside the sandbox later; the session transcripts and caches
#: the CLI itself writes (projects/, todos/, statsig/, ...) stay writable.
CLAUDE_PROTECTED_DIRS = ("plugins", "agents", "commands", "skills", "output-styles")
CLAUDE_PROTECTED_FILES = ("settings.json", "settings.local.json", ".credentials.json",
                          "CLAUDE.md")

#: The metadata probes' timeout (the version read the worker gate shares).
PREFLIGHT_TIMEOUT_SECONDS = 30


def claude_config_dir():
    """The Claude CLI's configuration directory: ``CLAUDE_CONFIG_DIR`` when
    the environment names one (Orca's hosted profiles do), ``~/.claude``
    otherwise."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") \
        .expanduser().resolve()


def claude_protected_paths(config_dir=None):
    """(dirs, files) inside the claude config dir that stay read-only (the
    config dir itself remains a writable root: the CLI writes its session
    transcripts and caches there, and ``--resume`` reads them back)."""
    config = Path(config_dir) if config_dir is not None else claude_config_dir()
    return ([config / name for name in CLAUDE_PROTECTED_DIRS],
            [config / name for name in CLAUDE_PROTECTED_FILES])


def claude_tools(tools):
    """The granted tool names mapped onto the CLI's own tool list, order
    kept, duplicates removed."""
    return [CLAUDE_TOOL_MAP[name] for name in dict.fromkeys(tools or [])
            if name in CLAUDE_TOOL_MAP]


def claude_version(resolved, timeout=PREFLIGHT_TIMEOUT_SECONDS):
    """The installed claude CLI's version, or ``(None, reason)`` when it
    cannot be read — a ``--version`` run, metadata only, never a model call
    or a credential read (the codex worker's ONE-reader pattern)."""
    try:
        result = subprocess.run([resolved, "--version"], capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"claude --version could not run: {exc}"
    found = CLAUDE_VERSION_RE.search(result.stdout)
    if result.returncode or not found:
        detail = (result.stdout or result.stderr).strip()[:200] or f"exit {result.returncode}"
        return None, f"unrecognised claude --version output: {detail!r}"
    return found[1], None


def worker_command(cfg, model, effort, tools, session=None, add_dirs=()):
    """The Claude worker/reviewer launch argv (item 8c-1): ``claude -p`` with
    stream-json output — the CLI only streams it together with ``--verbose``
    — the model and effort of the resolved role, and the prompt on stdin
    (the launcher runs the process with the folder as its cwd). Sessions
    persist (never ``--no-session-persistence``) so ``--resume <session>``
    can continue a recorded conversation. The confinement is the harness's
    Seatbelt wrapper around this argv; the CLI's own ``--restricted`` mode
    follows the same write set through ``--add-dir``. MCP servers, plugins
    and user settings stay off — the manager launch's isolation (strict MCP
    config, an empty server set, the ``--settings`` payload)."""
    cmd = [cfg.claude_bin, "--print",
           *(["--model", model] if model else []), *(["--effort", effort] if effort else []),
           "--output-format", "stream-json", "--verbose",
           "--restricted",
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
           "--tools", ",".join(claude_tools(tools)),
           "--permission-mode", "acceptEdits", "--permission-prompts", "none",
           "--settings", manager_settings()]
    if session:
        cmd.extend(["--resume", session])
    for root in add_dirs:
        cmd.extend(["--add-dir", str(root)])
    return cmd


def claude_answer(raw, err, returncode, timezone=None):
    """Strict parsing of one recorded Claude worker run (item 8c-1, beside
    ``pi_answer``/``jcode_answer``/``codex_answer``). Success needs a final
    ``result`` event whose text is the answer, with one enclosing ```json
    fence normalized as the other readers do. An error result, a nonzero
    exit or a rejected ``rate_limit_event`` is classified through
    :func:`error_from` — drained with the event's reset epoch (the
    usage-limit signal the manager path already recognises), transient for
    transport failures — and judged only from what the CLI itself reported
    (the result event and stderr), never from the conversation, which may
    discuss limits of its own."""
    events, unreadable, count = jsonl(raw)
    torn = [number for number in unreadable if number < count]
    if torn:
        # A killed or crashed claude stops mid-write, so only the last line may be torn.
        raise ProviderError(f"Unreadable claude output at line {torn[0]} of {count}")
    results = [event for event in events if event.get("type") == "result"]
    result = results[-1] if results else {}
    infos = [event.get("rate_limit_info", {}) for event in events
             if event.get("type") == "rate_limit_event"]
    rejected = any(info.get("status") == "rejected" for info in infos)
    now = time.time()
    resets = [info["resetsAt"] for info in infos
              if isinstance(info.get("resetsAt"), (int, float)) and info["resetsAt"] > now]
    if result.get("is_error") or returncode or rejected:
        if not results and not rejected and not err.strip():
            # A crashed or killed CLI reports nothing at all (no result
            # event, no rejected rate window, empty stderr — an OOM kill or
            # native crash; codex_answer's rule): transient, so the
            # checkpointed worktree resumes the stage instead of failing
            # the call with a classified-nowhere message.
            raise ProviderError(f"claude exited with code {returncode} without "
                                "reporting an error", transient=True)
        failure = error_from(json.dumps(result) + err, timezone=timezone)
        if rejected:
            failure.exhausted = True
        if failure.exhausted and resets:
            failure.reset_at = min(resets)
        raise failure
    if not results:
        # A torn or killed run: the worktree is checkpointed, so a transient
        # retry resumes the stage instead of accepting the partial text.
        raise ProviderError(f"claude stopped before its result event (exit code {returncode}): "
                            + (err.strip()[-1000:] or "no error output"), transient=True)
    answer = result.get("result") if isinstance(result.get("result"), str) else ""
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", answer, re.S)
    answer = fenced[1].strip() if fenced else answer.strip()
    if not answer:
        raise ProviderError("claude finished with an empty answer")
    return answer


def copy_claude_stream(src, dst, activity, on_session=None):
    """Copy the Claude worker's stream-json to the call log verbatim while
    keeping `activity` current (item 8c-1's read): a tool runs from its
    assistant ``tool_use`` block to the matching ``user`` ``tool_result``
    (so a hung tool shows as long-running exactly like the Pi and codex
    pumps), the run's session id is recorded the moment the ``system`` init
    event reports it (a run killed right after keeps a resumable session on
    record), and the final ``result`` event's token usage is kept beside the
    running tools."""
    running, saved, session_done, usage = {}, 0.0, False, None
    for line in src:
        now = time.time()
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        kind = event.get("type") if isinstance(event, dict) else None
        message = event.get("message") if isinstance(event, dict) \
            and isinstance(event.get("message"), dict) else {}
        if kind == "system" and not session_done \
                and isinstance(event.get("session_id"), str):
            session_done = True
            if on_session:
                on_session(event["session_id"])
        elif kind == "assistant":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    ident = block.get("id")
                    running[ident] = {"id": ident, "tool": block.get("name"),
                                      "target": target_of(block.get("input") or {}),
                                      "started_at": now}
        elif kind == "user":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    running.pop(block.get("tool_use_id"), None)
        elif kind == "result":
            running.clear()
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
        if kind in ("system", "assistant", "user", "result") \
                or now - saved >= ACTIVITY_INTERVAL:
            save_json(activity, {"running": list(running.values()),
                                 "last_output_at": now,
                                 **({"usage": usage} if usage else {})})
            saved = now
        dst.write(line)
        dst.flush()


class ClaudeRuntime(Runtime):
    """The Claude Code runtime: a seatbelt-confined one-shot manager launch
    (the greeting runs unwrapped), stream-json answers and the rate-limit
    windows read out of every response — and, since item 8c-1, the worker
    and reviewer roles: the same Seatbelt confinement with the worker's
    write set, ``--resume <session>`` conversations and the strict
    :func:`claude_answer`, gated on the stored boundary-probe result for the
    installed CLI version."""

    name = "claude"
    confinement = "seatbelt"
    roles = ("manager", "worker", "reviewer")
    supports = {"structured_output": True, "resume": True, "usage": True,
                "drained": True, "memory_extension": False, "empty_tool_selection": False}
    #: The tools a report-only repair may keep (read/search only: claude has
    #: none of the Pi memory tools).
    repair_tool_baseline = REPAIR_READ_TOOLS
    #: The account whose quota metadata this runtime's calls record (the
    #: claude worker drains the claude account, never the zai primary).
    quota_provider = "claude"
    #: The reviewer prompt's write-boundary sentence for this runtime: a
    #: claude reviewer keeps no memory store, so only its scratch is
    #: writable (the CLI's own config dir is its state, not the work's).
    reviewer_writable_note = "Only your scratch is writable. "
    #: The role-prompt paragraph naming this runtime's tool surface: the
    #: CLI's own file, search and shell tools under the Seatbelt profile.
    worker_prompt_note = ("\nWorker runtime: claude (Claude Code), model and effort from the "
                          "assignment. Tool surface: the CLI's own file, search and shell tools "
                          "(Read/Write/Edit/Glob/Grep/LS/Bash), confined by the harness's "
                          "Seatbelt profile to the folder, the scratch and the approved "
                          "grants; the granted_tools list is advisory. This runtime has no "
                          "remember/recall, mcp or graph_query tools.")

    # -- 1. launch ---------------------------------------------------------

    def greeting(self, cfg, effort, cwd, output, schema, model):
        """The tool-free usage greeting argv."""
        return greeting_command(cfg, model, effort, cwd, output, schema)

    def manager_launch(self, cfg, model, effort, boundary, output, schema, profile,
                        parity=True, mcp_servers=()):
        """The manager launch: the Seatbelt wrapper, the profile and the
        Claude CLI's own arguments (the manager counterpart of question 1 —
        the manager adapters answer ``manager_launch``/``manager_read``, the
        worker question ``launch`` stays the base class's)."""
        return manager_command(cfg, model, effort, boundary, output, schema, profile,
                               parity=parity, mcp_servers=mcp_servers)

    def launch_profile(self, profile, boundary):
        """Write the Seatbelt profile the launch is confined by."""
        profile.write_text(boundary.seatbelt())

    def launch_gate(self, cfg, store, surface_overrides=None):
        """Claude managers have no metadata gate of their own."""

    #: Claude managers keep their existing launch path: no offline metadata
    #: gate exists, so the façade's preflight accessor finds none.
    tool_preflight = None

    # -- the worker and reviewer roles (item 8c-1) --------------------------

    def preflight(self, cfg, effort=None, store=None):
        """The worker readiness gate: resolve the installed CLI, read its
        version, and refuse (needs_setup) unless a passing boundary-probe
        result is stored for exactly that version — the probe proves the
        Seatbelt write set holds on the installed CLI (one allowed write
        inside, one refused write outside) before any worker launch.
        Returns None when the gate opens; the model and effort come from the
        resolved worker role."""
        resolved = shutil.which(cfg.claude_bin)
        if not resolved:
            return {"status": "needs_setup",
                    "reason": f"claude binary not found: {cfg.claude_bin!r}. Install "
                              "Claude Code, or point claude_bin at the executable, before "
                              "running a Claude worker",
                    "next": "Install Claude Code and retry; the Claude worker runtime "
                            "launches the CLI itself"}
        version, version_error = claude_version(resolved)
        if version is None:
            return {"status": "needs_setup",
                    "reason": version_error,
                    "next": f"Inspect the claude binary at {resolved!r} before running "
                            "a Claude worker"}
        probe = (store.meta(CLAUDE_PROBE_META_KEY) if store is not None else None) or {}
        if not (probe.get("ok") and probe.get("version") == version):
            return {"status": "needs_setup", "version": version,
                    "reason": "No passing Claude worker boundary probe is stored for "
                              f"claude {version}; the worker start is refused until the "
                              "confinement is proven for the installed version",
                    "next": "Run `doctor --sandbox --runtime claude` (it runs the Claude "
                            "worker boundary probe offline, whatever the profile selected) "
                            "and fix what it reports"}
        return None

    def pin_spec(self, spec, scratch, setup, resolved, integrations, workers=None):
        """Pin the worker's ``--add-dir`` set into the call spec: every
        writable root outside the working directory (the repository itself
        when the call works in a subdirectory, the scratch and the approved
        grants) for the wide launch, the scratch alone for the report
        repair — computed once at start under the repository lock so resumes
        and repairs replay the recorded boundary byte for byte. A reviewer's
        set is the scratch alone (its exported snapshot is read-only)."""
        scratch = str(Path(scratch))
        reviewer = isinstance(resolved, dict) and resolved.get("role") in REVIEW_ROLES
        roots = [scratch, *spec.get("writable_paths", ())]
        if not reviewer:
            roots = [spec["folder"], *roots]
        workdir = str(Path(spec["cwd"]))
        # The CLI's own --restricted mode already allows the working
        # directory; everything else writable rides as --add-dir.
        add_dirs = [str(Path(path)) for path in dict.fromkeys(roots)
                    if str(Path(path).resolve()) != str(Path(workdir).resolve())]
        spec["claude"] = {"add_dirs": add_dirs, "repair_add_dirs": [scratch]}

    def launch(self, providers, spec, tools, session, profile, report_only=False):
        """The worker/reviewer launch: the Seatbelt wrapper (the same one the
        manager gets), the profile the caller writes after this returns, and
        the pinned ``--add-dir`` set from the call spec."""
        pinned = spec.get("claude") or {}
        key = "repair_add_dirs" if report_only else "add_dirs"
        if not pinned.get(key):
            raise ProviderError(f"The call spec pins no claude add-dir set ({key}); "
                                "the call was recorded before item 8c-1")
        return [SANDBOX_EXEC, "-f", str(profile),
                *worker_command(providers.cfg, spec["model"], spec["effort"],
                                tools, session=session,
                                add_dirs=pinned[key])]

    def prompt_argv(self, cmd, prompt):
        return cmd  # claude reads the prompt on stdin, never in argv.

    def start(self, cmd, cwd, err, env):
        return subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=err, text=True, env=env, start_new_session=True)

    def send_prompt(self, proc, prompt):
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

    # -- 2. confinement ----------------------------------------------------

    def state_roots(self, roots, folder, scratch, grants, integration, report_only):
        """(writable_roots, protected_dirs, protected_files): a claude worker
        may write the CLI's own config dir (its session transcripts for
        ``--resume`` and its measured caches), with its settings,
        credentials and installed plugin code read-only — the same AM-013
        rule Pi's agent dir follows. The caller's generic `roots` (already
        reduced for a reviewer) stand beside it; a report repair needs only
        the scratch."""
        config = claude_config_dir()
        dirs, files = claude_protected_paths(config)
        if report_only:
            return [Path(scratch), config], dirs, files
        return [*roots, config], dirs, files

    # -- 3. read -----------------------------------------------------------

    def read(self, proc, out, activity, on_session=None):
        """The worker stream pump: every event once, activity from the
        tool_use/tool_result pairs, the session id from the init event, the
        token usage from the result event."""
        pump = threading.Thread(target=copy_claude_stream, daemon=True,
                                args=(proc.stdout, out, activity, on_session))
        pump.start()
        return pump

    # -- 3./4. read and answer ----------------------------------------------

    def manager_read(self, providers, raw, err, returncode, role, output, call_dir):
        """Parse the recorded stream into the answer (or a typed error) while
        recording the account window and the boundary denials."""
        return read(providers, raw, err, returncode, role, output, call_dir)

    def answer(self, raw, err, returncode, model, timezone=None):
        """The worker answer reader (see :func:`claude_answer`); the manager
        answers inside :meth:`manager_read`."""
        return claude_answer(raw, err, returncode, timezone=timezone)

    # -- 5. resume ----------------------------------------------------------

    def session_dir(self, scratch):
        """Claude keeps its session transcripts in its own config dir; there
        is no harness-side session directory under the call's scratch."""
        raise ValueError("the claude runtime keeps no session directory under the call scratch")

    def session_file(self, workers, call_id, scratch):
        """The session id the stream's init event recorded (the ``--resume``
        token), validated as one plain token."""
        sid = workers.recorded_session_id(call_id)
        return sid if isinstance(sid, str) and CLAUDE_SESSION_ID_RE.fullmatch(sid) else None

    def resume(self, workers, spec, scratch, record):
        """The ``--resume`` session id continuing `record`, or None for a
        fresh conversation. Claude sessions live in its own config dir, so
        the recorded id is all the harness carries."""
        if not record:
            return None
        sid = record.get("session")
        if not (isinstance(sid, str) and CLAUDE_SESSION_ID_RE.fullmatch(sid)):
            raise ProviderError(f"The resumed call's claude session is unusable: {sid!r}")
        return sid

    def continue_session(self, saved):
        """A transient retry continues the recorded session id in-process."""
        return saved

    # -- worker-path helpers (so no runtime-name branch remains) ------------

    def normalize_resume_tools(self, tools):
        """An empty selection has no claude meaning (unlike jcode's
        --disable-base-tools): keep the Pi behaviour."""
        return None if tools == [] else tools

    def verify_resume(self, spec, cfg):
        """Claude resumes need no per-runtime revalidation: sessions live in
        the CLI's own store and the start gate re-proves the CLI."""

    def resumed_tools(self, requested, integration, target_stage):
        """A claude integration adds no memory/mcp surface; the manager's
        choice is exactly what runs."""
        return requested

    def launch_env(self, spec, scratch, env):
        """Claude reads its configuration through CLAUDE_CONFIG_DIR: refuse a
        value resolving inside a host-private folder the Seatbelt profile
        makes unreadable (the manager launch's A8 rule) before the child can
        fail obscurely."""
        conflict = config_dir_conflict("claude", env, cwd=spec.get("cwd"))
        if conflict:
            variable, config, private = conflict
            raise ProviderError(
                f"Refusing to launch the claude worker: {variable} points at {config}, "
                f"inside {private}, which the sandbox makes unreadable, so the CLI could "
                f"not read its own configuration. Start the harness from a session without "
                f"{variable} (a plain terminal), or point {variable} at a readable folder "
                "outside the private one.")
        tmp = Path(scratch) / "claude-tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        return {**env, "CLAUDE_CODE_TMPDIR": str(tmp)}

    def worker_prompt(self, spec):
        """The claude worker's prompt addition: the bundled Ponytail baseline
        first — the CLI loads no extensions, so the governance baseline the
        other runtimes inject through their own surfaces rides in the prompt
        — followed by the tool-surface note."""
        pony = (spec.get("integrations") or {}).get("pony_prompt")
        if not pony:
            return self.worker_prompt_note
        return Path(pony).read_text(encoding="utf-8") + self.worker_prompt_note

    # -- usage -------------------------------------------------------------

    def quota(self, cfg, store):
        """The account's quota metadata."""
        return quota(cfg, store)

    def quota_state(self, raw, cfg, now):
        """The normalized (reset, blocked) window of one quota read."""
        return quota_state(raw, cfg, now)

    def record_events(self, store, messages):
        """The rate-limit recorder (``CLIProviders.record_claude_events``
        delegates here)."""
        return record_claude_events(store, messages)
