"""The runtime adapter interface (item 8a).

One small adapter class per agent CLI the harness launches, answering five
questions — launch, confinement, read, answer and resume — so the core code
(worker, engine, reviewers, maintenance) never branches on a runtime name
again. Behaviour is unchanged by the move: the same argv, environment,
sandbox profile, prompts, parsing results and recorded call files
(``.docs/specs/next-update-item8a-runtime-adapters.md``).

This module also owns the provider-error classification every adapter shares
(moved from ``providers.py``, which re-exports it): :class:`ProviderError`
with its exhaustion/reset/transient shape, :func:`error_from` and
:func:`jsonl`. Stages 8a-1/8a-2 registered the four adapters: the Pi and
jcode workers and the Claude and Codex managers.
"""
import json
import os
import re
import signal
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

__all__ = ["ProviderError", "UnknownRuntime", "Runtime", "error_from", "jsonl",
           "stop_process", "ACTIVITY_INTERVAL", "save_json", "target_of"]

#: Seconds between activity saves while a CLI only streams (no tool events).
ACTIVITY_INTERVAL = 5


def stop_process(proc):
    """Terminate one launched CLI's whole process group: TERM, then KILL
    after five seconds (moved from ``providers.py``, which re-exports it)."""
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


class ProviderError(RuntimeError):
    def __init__(self, message, *, exhausted=False, reset_at=None, transient=False):
        super().__init__(message)
        self.exhausted = exhausted
        self.reset_at = reset_at
        self.transient = transient


class UnknownRuntime(KeyError):
    """A runtime name the registry has no adapter for."""


def target_of(args):
    """One line naming what a tool call works on."""
    target = args.get("command") or args.get("path") or json.dumps(args)[:200]
    return " ".join(str(target).split())[:200]


def save_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    os.replace(temporary, path)


LIMIT_RE = re.compile(r"usage_limit_reached|rate_limit_error|rate_limit_exceeded|insufficient_quota|usage limit|hit your limit|out of extra usage|quota.{0,30}(?:exceeded|exhausted)|rate limit|too many requests", re.I)

RESET_RE = re.compile(r'"(?:resets_at|resetsAt|reset_at)"\s*:\s*(\d{10})(?!\d)')

# Z.ai's exhaustion body (bug AM-014): {"error": {"code": "1310", "message":
# "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-11-01 00:00:00"}}.
# The quoted or bare code marks exhaustion; the sentence prints the reset in the
# account's wall-clock time, which is the profile's zone, never UTC epoch fields.
# 1308 is the 5-hour limit ("Usage limit reached for 5 hour"), same sentence.
ZAI_LIMIT_RE = re.compile(r'"code"\s*:\s*"?(?:1308|1310)"?(?!\d)')
ZAI_RESET_RE = re.compile(r'will reset at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', re.I)


# Transport and server-load failures that say nothing about the job. Long supervisor
# calls over a proxied link drop routinely, and a model at capacity recovers within
# minutes; terminating the job on one loses hours of accepted work.
TRANSIENT_RE = re.compile(
    r"ECONNRESET|ECONNREFUSED|ETIMEDOUT|EPIPE|ENOTFOUND|EAI_AGAIN"
    r"|connection (?:dropped|reset|closed|error|aborted)|socket hang ?up"
    r"|timed out|timeout|premature close|network error"
    r"|\b(?:502|503|504|529)\b|bad gateway|service unavailable|gateway time"
    r"|at capacity|overloaded|server (?:is )?busy"
    r"|connection failed|error sending request|routing discovery failed|Reconnecting\.\.\.",
    re.I)


def error_from(message, timezone=None):
    """Classify a provider-reported error. `timezone` (an IANA zone name) reads
    Z.ai's wall-clock reset sentence; callers that pass none get UTC. Epoch reset
    fields keep precedence, and a missing or malformed reset is never fabricated."""
    reset = RESET_RE.search(message)
    zai = ZAI_LIMIT_RE.search(message)
    zai_reset = None
    if zai:
        found = ZAI_RESET_RE.search(message)
        if found:
            try:
                local = datetime.strptime(found[1], "%Y-%m-%d %H:%M:%S")
                zai_reset = local.replace(tzinfo=ZoneInfo(timezone or "UTC")).timestamp()
            except (ValueError, KeyError, OverflowError):
                zai_reset = None  # an unusable date or zone is no reset at all
    exhausted = bool(LIMIT_RE.search(message)) or bool(zai)
    return ProviderError(message[-3000:], exhausted=exhausted,
                         reset_at=float(reset[1]) if reset else zai_reset,
                         transient=not exhausted and bool(TRANSIENT_RE.search(message)))


def jsonl(raw):
    """Decode JSON Lines. Returns the decoded objects and the 1-based numbers of
    non-blank lines that did not decode, out of how many there were.

    Lines end only at "\\n": str.splitlines() also breaks at U+2028, U+2029, U+0085
    and other separators that JSON allows raw inside strings, which tore events
    apart whenever a worker read or wrote a file containing one.
    """
    lines = [line for line in raw.split("\n") if line.strip()]
    events, unreadable = [], []
    for number, line in enumerate(lines, 1):
        try:
            events.append(json.loads(line))
        except ValueError:
            unreadable.append(number)
    return events, unreadable, len(lines)


class Runtime:
    """The five questions every adapter answers. The base class only names
    them; one concrete subclass lives in ``runtimes/<name>.py``.

    1. **launch** — the complete argv of one non-interactive run (model,
       effort, cwd, tools, session for resume), inside this runtime's
       confinement wrapper.
    2. **confinement** — ``"seatbelt"`` (the harness wraps the process in
       ``sandbox-exec``) or ``"native"`` (the CLI's own permission system).
    3. **read** — pump the CLI's event stream into the call log while keeping
       the activity record current.
    4. **answer** — the final report text, or a typed :class:`ProviderError`.
    5. **resume** — the session argument(s) that continue a recorded
       conversation, or the refusal when it cannot.

    Beside the five, an adapter carries ``name``, a ``supports`` record (the
    axes later plan steps degrade on) and whatever narrow helpers the worker
    path needs to stay free of runtime-name branches (tool admission, the
    write boundary's state roots, prompt fragments). Adapters are stateless
    singletons: every method takes its context as arguments.
    """

    #: The registry name, also the `worker_runtime` a call spec records.
    name = None
    #: "seatbelt" (the harness wraps the process) or "native" (the CLI's own).
    confinement = "seatbelt"
    #: Which roles this runtime can serve: "worker" and "reviewer" for the
    #: Pi/jcode CLIs, "manager" for the Claude/Codex supervisors (item 8b gave
    #: the worker runtimes the reviewer role they already ran; OCR, the third
    #: reviewer backend, is not a runtimes/ adapter).
    roles = ()
    #: The degradation axes of plan item 8: structured output, session resume,
    #: token usage and a drained/quota signal, plus the worker-path facts the
    #: core code asks about (the memory extension, an empty tool selection).
    supports = {}
    #: A runtime-owned model and effort, when overrides cannot inherit a role's identity.
    fixed_identity = None

    # -- 1. launch ---------------------------------------------------------

    def preflight(self, cfg, effort=None, store=None):
        """The runtime's readiness gate before anything is snapshotted or
        spawned: the per-call launch facts (a dict), a needs_setup result the
        caller returns to the manager, or None when the runtime needs no
        gate of its own. `store` is the controller's store, for gates that
        read a stored qualification (the codex worker's boundary probe)."""
        return None

    def reviewer_preflight(self, cfg, effort=None, store=None):
        return self.preflight(cfg, effort, store=store)

    def pin_spec(self, spec, scratch, setup, resolved, integrations, workers=None):
        """Pin the runtime's per-call state into the call spec (the default
        runtime has none). `workers` is the WorkerCalls instance, for
        runtimes whose pinned state needs the controller's protected-path
        set (the codex worker's native permission tables)."""

    def launch(self, providers, spec, tools, session, profile, report_only=False):
        """The complete sandboxed worker argv for one call spec: the
        confinement wrapper, the profile, and the CLI's own arguments.
        `session` is the adapter's own resume token (see :meth:`resume`) or
        None for a fresh conversation; `tools` are the effective tools (a
        report repair already reduced them); `report_only` marks the
        one-turn report repair, whose write boundary is reduced (a
        natively-confined runtime narrows its own profile with it)."""
        raise NotImplementedError

    def prompt_argv(self, cmd, prompt):
        """The argv with the prompt delivered the way this CLI takes it."""
        raise NotImplementedError

    def start(self, cmd, cwd, err, env):
        """Spawn the worker process (its stdin shape differs per CLI)."""
        raise NotImplementedError

    def send_prompt(self, proc, prompt):
        """Hand the prompt to a started process (stdin write, or nothing)."""
        raise NotImplementedError

    #: The role-prompt paragraph naming this runtime's tool surface (empty
    #: for Pi, which speaks the harness's own tool names).
    worker_prompt_note = ""

    def worker_prompt(self, spec):
        """The role-prompt paragraph this runtime appends to an integrated
        worker prompt: the tool-surface note by default — a runtime that
        loads no extensions of its own (the codex worker, item 4a) overrides
        this to deliver its governance baseline in the prompt too."""
        return self.worker_prompt_note

    # -- 2. confinement ----------------------------------------------------

    def state_roots(self, roots, folder, scratch, grants, integration, report_only):
        """(writable_roots, protected_dirs, protected_files) adjusted for this
        runtime's own state (Pi's agent dir and its protected paths; jcode
        keeps everything inside the call's scratch). `roots` are the
        caller's generic roots, already reduced for a reviewer."""
        raise NotImplementedError

    # -- 3. read -----------------------------------------------------------

    def read(self, proc, out, activity, on_session=None):
        """Start the stream pump that copies the CLI's events to the call log
        while keeping `activity` current, and return its thread."""
        raise NotImplementedError

    # -- 4. answer ----------------------------------------------------------

    def answer(self, raw, err, returncode, model, timezone=None):
        """The final report text from one run, or a typed ProviderError."""
        raise NotImplementedError

    # -- 5. resume ----------------------------------------------------------

    def resume(self, workers, spec, scratch, record):
        """The launch's session argument(s) continuing `record` (a call's
        resume record), or for a fresh conversation when it is None."""
        raise NotImplementedError

    def continue_session(self, saved):
        """The session argument(s) continuing a saved session file in-process
        (a transient retry, a report repair)."""
        raise NotImplementedError
