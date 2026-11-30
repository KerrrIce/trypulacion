"""The Pi runtime adapter (item 8a-1).

Everything the harness knows about launching Pi and reading its answers,
moved byte for byte from ``providers.py`` (the zai branch of
``CLIProviders.command``, ``pi_errors``, ``pi_answer``) and ``worker.py``
(the Pi stream pump and session rules). ``providers`` keeps the public names
as thin delegations, so recorded calls, tests and older import paths are
unchanged.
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
from ..sandbox import SANDBOX_EXEC, pi_protected_paths
from .base import (ACTIVITY_INTERVAL, ProviderError, Runtime, error_from, jsonl,
                   save_json, target_of)

#: The read/search tools a report-only repair may keep from the original
#: selection, plus the remember/recall baseline a version-2 Pi integration
#: mandates (moved from worker.py; jcode keeps only the read/search set).
REPAIR_READ_TOOLS = ("read", "grep", "find", "ls")
REPAIR_MEMORY_TOOLS = ("remember", "recall")

#: Pi pairs tool calls by toolCallId (worker.trace's Pi half).
TOOL_EVENT_RE = re.compile(r'^\{\s*"type"\s*:\s*"tool_execution_(start|end)"')

PI_MANAGER_PROBE_KEY = "pi_manager_probe"


def pi_version(binary, cwd=None):
    resolved = shutil.which(binary)
    if resolved:
        try:
            result = subprocess.run([resolved, "--version"], capture_output=True,
                                    text=True, timeout=10, cwd=cwd,
                                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                         "TMPDIR": os.environ.get("TMPDIR", "/tmp")})
            version = result.stdout.strip()
            if result.returncode == 0 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)+(?:[-+][\w.-]+)?", version):
                return version
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def pi_errors(events, err):
    """What Pi itself reported about a run: the final message's error, its retry
    outcome and its stderr. Never the conversation, whose files and command output
    may mention limits, resets or timeouts of their own."""
    reported = []
    ends = [event for event in events if event.get("type") == "agent_end"]
    final = (ends[-1].get("messages") or [{}])[-1] if ends else {}
    if isinstance(final, dict) and final.get("errorMessage"):
        reported.append(str(final["errorMessage"]))
    for event in events:
        if event.get("type") == "auto_retry_end" and event.get("finalError"):
            reported.append(str(event["finalError"]))
    if err.strip():
        reported.append(err.strip()[-2000:])
    return "\n".join(dict.fromkeys(reported))


# Pi's JSON mode re-sends the whole message so far on every streamed token and
# every tool-output chunk. These snapshots are progress only (agent_end carries
# the final messages); at max thinking they grow the log quadratically, to GBs.
PI_PROGRESS_RE = re.compile(r'^\{\s*"type"\s*:\s*"(?:message_update|tool_execution_update)"')


def copy_without_progress(src, dst):
    for line in src:
        if not PI_PROGRESS_RE.match(line):
            dst.write(line)
            dst.flush()


# The discovery-suppression flags the zai worker command applies itself; a
# version-2 manifest's worker_flags never repeat them, and every other flag
# (the -e extension pairs, --skill paths, --append-system-prompt) passes
# through unchanged.
PI_WORKER_FLAG_EXCLUSIONS = ("--no-extensions", "--no-skills", "--no-prompt-templates",
                             "--no-themes", "--no-context-files", "--no-approve")


def pi_command(cfg, role, effort, cwd, output, schema, model=None, tools=None, session=None,
               integrations=None):
    """The Pi worker and wake-greeting command (the zai branch of
    ``CLIProviders.command``, unchanged). Managers use manager_command. `session`
    holds Pi's session arguments for a worker whose conversation is kept;
    anything else runs without one."""
    if role not in ("worker", "quota_probe"):
        raise ProviderError("Pi/Z.ai is configured for workers and wake greetings only")
    session = session if role == "worker" and session else ["--no-session"]
    cmd = [cfg.pi_bin, *(["--provider", "zai", "--model", model] if model else []),
           *(["--thinking", effort] if effort else []), "--mode", "json", "--print", *session,
           "--no-skills", "--no-prompt-templates", "--no-themes",
           "--no-context-files", "--no-approve"]
    # Keep quota probes and already-pinned version-1 calls isolated.
    if role == "quota_probe" or (integrations and integrations.get("version", 1) == 1):
        cmd.append("--no-extensions")
    elif integrations and integrations.get("extension_discovery") is False:
        # Stage 5 (s5-reviewer-no-discovery): a review role's manifest
        # records its discovery policy; --no-extensions turns Pi's
        # extension discovery and built-in extensions off so a fresh
        # reviewer never receives claude-mem's injected memories, while
        # the explicit -e leaves above still load. The flag follows the
        # pinned manifest exactly: a review call started before this
        # change recorded no policy and keeps its recorded argv on
        # resume and report repair.
        cmd.append("--no-extensions")
    if role == "quota_probe":
        # The wake greeting reads the worker account's usage window only.
        cmd.extend(["--no-tools", "--system-prompt",
                    "Reply with exactly: hello. Do not use tools."])
    else:
        # The manager decides the worker's capability surface per stage.
        cmd.extend(["--tools", ",".join(tools or cfg.worker_tools)])
        if integrations:
            # The controller already validated/pinned sources and normalized effective tools.
            # The discovery-off flags are applied above (version 2 keeps
            # extension discovery ON so the user's own Pi extensions —
            # including rtk.ts, see docs/plans/specs/s5-task6a-rtk-worker.md —
            # load beside the harness's explicit -e leaves, which pass
            # through unchanged: the RTK output-filter leaf travels in
            # worker_flags as an ("-e", path) pair, Stage 5 Task 6a).
            flags = integrations["worker_flags"]
            cmd.extend(flag for flag in flags
                       if flag not in PI_WORKER_FLAG_EXCLUSIONS)
    return cmd


def pi_answer(raw, err, returncode, model, timezone=None, unfence=True):
    # JSON mode can exit zero after a failed model call. Use the final
    # agent_end, so errors recovered by Pi's own retries do not fail a job.
    # Failures are judged only from what Pi reported (pi_errors), never from
    # the conversation, which may discuss limits and resets of its own.
    # Callers without a profile timezone keep the backwards-compatible UTC default.
    events, unreadable, count = jsonl(raw)
    torn = [number for number in unreadable if number < count]
    if torn:
        # A killed or crashed Pi stops mid-write, so only the last line may be torn.
        raise ProviderError(f"Unreadable Pi output at line {torn[0]} of {count}")
    ends = [event for event in events if event.get("type") == "agent_end"]
    if not ends:
        # Pi stopped before finishing. The worktree is checkpointed, so a
        # transient retry resumes the stage instead of holding it as an error.
        raise ProviderError(f"Pi stopped before its final agent_end (exit code {returncode}): "
                            + (err.strip()[-1000:] or "no error output"), transient=True)
    if returncode or ends[-1].get("willRetry"):
        reported = pi_errors(events, err)
        if not reported:
            raise ProviderError(f"Pi exited with code {returncode} without reporting an error",
                                transient=True)
        raise error_from("Incomplete Pi call: " + reported, timezone=timezone)
    messages = ends[-1].get("messages", [])
    result = messages[-1] if messages else {}
    if result.get("role") != "assistant":
        raise ProviderError("Pi finished without an assistant report")
    if result.get("stopReason") in ("error", "aborted"):
        raise error_from(result.get("errorMessage") or "Pi call failed or aborted",
                         timezone=timezone)
    if result.get("stopReason") != "stop":
        raise ProviderError("Pi report incomplete: " + str(result.get("stopReason")))
    if model is not None and (result.get("provider"), result.get("model")) != ("zai", model):
        raise ProviderError("Pi returned a different provider/model than requested")
    answer = "\n".join(block["text"] for block in result.get("content", [])
                       if block.get("type") == "text").strip()
    # Normalize one conventional enclosing fence. Other worker text is
    # preserved for the supervisor to interpret and review.
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", answer, re.S)
    return fenced[1].strip() if fenced and unfence else answer


def copy_with_activity(src, dst, activity):
    """Copy Pi's events to its log, minus progress snapshots, and keep `activity`
    up to date: the tools started but not yet finished, and when Pi last wrote
    anything at all, streamed thinking included. A hung command shows there,
    though the log only records tools once they end."""
    running, saved = {}, 0.0
    for line in src:
        now = time.time()
        event = TOOL_EVENT_RE.match(line)
        if event:
            try:
                details = json.loads(line)
            except ValueError:
                details = {}
            ident = details.get("toolCallId")
            if event[1] == "start":
                running[ident] = {"id": ident, "tool": details.get("toolName"),
                                  "target": target_of(details.get("args") or {}), "started_at": now}
            else:
                running.pop(ident, None)
        if event or now - saved >= ACTIVITY_INTERVAL:
            save_json(activity, {"running": list(running.values()), "last_output_at": now})
            saved = now
        if not PI_PROGRESS_RE.match(line):
            dst.write(line)
            dst.flush()


class PiRuntime(Runtime):
    """The default worker runtime: the zai GLM worker and reviewer through the
    installed Pi CLI, seatbelt-confined, with Pi's own session files. Since
    item 8b the adapter carries the reviewer role beside the worker one (the
    review calls it already ran); the roles section of the profile may name it
    for the reviewer."""

    name = "pi"
    confinement = "seatbelt"
    roles = ("worker", "reviewer", "manager")
    supports = {"structured_output": True, "resume": True, "usage": True,
                "drained": True, "memory_extension": True, "empty_tool_selection": False}
    #: The tools a report-only repair may keep (read/search plus memory).
    repair_tool_baseline = REPAIR_READ_TOOLS + REPAIR_MEMORY_TOOLS
    #: The reviewer prompt's write-boundary sentence for this runtime.
    reviewer_writable_note = "Only your memory store and scratch are writable. "
    #: The role-prompt paragraph naming this runtime's tool surface (empty:
    #: Pi speaks the harness's own tool names).
    worker_prompt_note = ""
    #: The account whose quota metadata this runtime's calls record (pi and
    #: jcode share the one Z.ai account; the codex worker has its own).
    quota_provider = "zai"
    tool_preflight = None
    manager_json_report = True
    gate_before_greeting = True

    # -- 1. launch ---------------------------------------------------------

    def manager_launch(self, cfg, model, effort, boundary, output, schema, profile,
                       parity=True, mcp_servers=()):
        return [SANDBOX_EXEC, "-f", str(profile), cfg.pi_bin, *(["--provider", "zai"] if model else []),
                *(["--model", model] if model else []), *(["--thinking", effort] if effort else []), "--mode", "json", "--print",
                "--session-dir", str(boundary.scratch / "pi-manager-sessions" / output.parent.name),
                "--session-id", output.parent.name, "--no-extensions", "--no-mcp", "--no-skills",
                "--no-prompt-templates", "--no-themes", "--no-context-files",
                "--no-approve", "--tools", "read,bash,edit,write,grep,find,ls"]

    def launch_profile(self, profile, boundary):
        profile.write_text(boundary.seatbelt())

    def launch_gate(self, cfg, store, surface_overrides=None):
        version = pi_version(cfg.pi_bin)
        probe = store.meta(PI_MANAGER_PROBE_KEY) or {}
        if not version or not probe.get("ok") or probe.get("version") != version:
            raise ProviderError("Pi manager boundary is not qualified for the installed version; "
                                "run `doctor --sandbox --runtime pi`")

    def manager_read(self, providers, raw, err, returncode, role, output, call_dir, model):
        return pi_answer(raw, err, returncode, model, timezone=providers.cfg.timezone, unfence=False)

    def quota(self, cfg, store):
        raise ProviderError("No quota metadata reader for Pi; use the wake greeting and call errors")

    def launch(self, providers, spec, tools, session, profile, report_only=False):
        pi = providers.command("zai", "worker", spec["effort"], spec["cwd"], None, None,
                               spec["model"], tools, session=session,
                               integrations=spec.get("integrations"))
        return [SANDBOX_EXEC, "-f", str(profile), *pi]

    def prompt_argv(self, cmd, prompt):
        return cmd  # Pi takes the prompt on stdin, never in argv.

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
        """(writable_roots, protected_dirs, protected_files): a Pi worker may
        write Pi's agent dir; its configuration, installed code and
        credentials stay read-only (AM-013). The caller's generic `roots`
        (already reduced for a reviewer) are replaced wholesale, exactly as
        the pre-adapter code did."""
        roots = [folder, scratch, Path.home() / ".pi", *grants]
        if integration and integration["role"] in REVIEW_ROLES:
            memory = Path(integration["memory_dir"]) if integration.get("memory_dir") else None
            roots = [scratch, Path.home() / ".pi", *([memory] if memory else [])]
        if report_only:
            memory = Path(integration["memory_dir"]) if integration.get("memory_dir") else None
            roots = [scratch, Path.home() / ".pi", *([memory] if memory else [])]
        pi_dirs, pi_files = pi_protected_paths()
        return roots, pi_dirs, pi_files

    # -- 3. read -----------------------------------------------------------

    def read(self, proc, out, activity, on_session=None):
        """The Pi stream pump: final events only (progress snapshots dropped),
        activity from tool_execution_start/end pairs."""
        pump = threading.Thread(target=copy_with_activity, daemon=True,
                                args=(proc.stdout, out, activity))
        pump.start()
        return pump

    # -- 4. answer ----------------------------------------------------------

    def answer(self, raw, err, returncode, model, timezone=None):
        return pi_answer(raw, err, returncode, model, timezone=timezone)

    # -- 5. resume ----------------------------------------------------------

    def session_dir(self, scratch):
        return Path(scratch) / "session"

    def resume(self, workers, spec, scratch, record):
        sessions = str(self.session_dir(scratch))
        if record:
            return ["--fork", record["session"], "--session-dir", sessions]
        return ["--session-dir", sessions]

    def continue_session(self, saved):
        return ["--session", str(saved)]

    def session_file(self, workers, call_id, scratch):
        """The newest session log Pi kept for the call."""
        files = sorted(self.session_dir(scratch).glob("*.jsonl"),
                       key=lambda path: path.stat().st_mtime)
        return files[-1] if files else None

    # -- worker-path helpers (so no runtime-name branch remains) ------------

    def normalize_resume_tools(self, tools):
        """Pi's legacy empty selection keeps the recorded call's tools."""
        return None if tools == [] else tools

    def verify_resume(self, spec, cfg):
        """Pi resumes need no per-runtime revalidation."""

    def resumed_tools(self, requested, integration, target_stage):
        """The effective tools a resumed integrated Pi call gets: the memory
        and MCP surfaces the integration mandates are re-added."""
        memory = "plugins" not in integration or "pi_memory" in integration["plugins"]
        return list(dict.fromkeys([*requested, *(["remember", "recall"] if memory else []),
            *(["mcp"] if memory and integration.get("version", 1) >= 2 and
                target_stage.get("role", "implement") not in REVIEW_ROLES else []),
            *(["read"] if target_stage.get("skills") else [])]))

    def launch_env(self, spec, scratch, env):
        return env
