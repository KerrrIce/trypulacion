"""The jcode runtime adapter (item 8a-1).

The jcode worker's launch command and strict answer parsing (moved from
``providers.py``), its ndjson stream pump and session copying (moved from
``worker.py``) and the per-call readiness gate (moved from
``WorkerCalls.start``). Configuration parsing stays in ``agent_harness/jcode.py``;
``providers`` and ``worker`` keep the public names as thin delegations.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

from ..integrations import verify_jcode_home
from ..jcode import (JCODE_EFFORT, JCODE_PROVIDER_PROFILE, JCODE_WORKER_MODEL,
                     JcodeSetupError, ensure_pinned_jcode_home, inherited_jcode_switches,
                     jcode_environment, jcode_home_dir, jcode_launch_info, jcode_tool_map,
                     parse_jcode, prepare_jcode_home, read_api_key, resolve_jcode_bin,
                     SUPPORTED_JCODE_VERSIONS)
from ..sandbox import SANDBOX_EXEC
from .pi import REPAIR_READ_TOOLS
from .base import ACTIVITY_INTERVAL, ProviderError, Runtime, error_from, jsonl, save_json, target_of

#: A call id as the controller accepts it (worker.py owns the same spelling).
CALL_ID_RE = re.compile(r"[0-9a-f]{12}")

#: A jcode session id as the controller accepts it: one plain name — no
#: separators, no leading dot, bounded length. Real ids look like
#: session_spider_1793182386221_89b603401a226e1b (B1), but the id is untrusted
#: worker output, so it is validated before any path join and the resolved
#: location is re-checked besides.
JCODE_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def manager_jcode_version(binary, cwd=None):
    try:
        proc = subprocess.run([str(binary), "version", "--json"], cwd=cwd,
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                   "TMPDIR": os.environ.get("TMPDIR", "/tmp")},
                              capture_output=True, text=True, timeout=20)
        version = json.loads(proc.stdout).get("semver") if proc.returncode == 0 else None
        return version if isinstance(version, str) and version.strip() else None
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None


def safe_jcode_session_id(sid):
    """The session id when it is a safe single path component, else None."""
    return sid if isinstance(sid, str) and JCODE_SESSION_ID_RE.fullmatch(sid) else None


def jcode_command(binary, cwd, tools, resume=None):
    """The jcode worker command (plan Part B): a headless ndjson run against
    the fixed zai-harness profile and glm-5.3-flash at max thinking (set in
    the per-call config.toml, not on the command line), with exactly the
    mapped tools. An empty mapping really disables the base tools
    (`--disable-base-tools`, B1 §2), and `--resume` appears only for a
    continued conversation. The caller appends the prompt as jcode's
    positional argument."""
    cmd = [str(binary), "run", "--ndjson", "--no-update", "-C", str(cwd),
           "--provider-profile", JCODE_PROVIDER_PROFILE, "-m", JCODE_WORKER_MODEL]
    mapped = jcode_tool_map(tools)
    cmd.extend(["--tools", ",".join(mapped)] if mapped else ["--disable-base-tools"])
    if resume:
        cmd.extend(["--resume", resume])
    return cmd


def jcode_answer(raw, err, returncode, timezone=None, unfence=True):
    """Strict parsing of one jcode ndjson run against B1's measured event
    contract (docs/JCODE_WORKER_NOTES.md §1/§5). jcode sorts its event
    keys, so `type` is routinely the last field: every line is parsed as
    JSON, never matched with Pi's type-first regexes. The exit code alone
    proves nothing — a torn stream ends with `stop_reason: null` and still
    exits 0 — so success needs the `start` event's exact pinned identity
    (zai-harness/glm-5.3-flash, the jcode.py constants), a final
    `message_end` with `stop_reason == "stop"`; anything less is a transient interruption,
    never a success. The answer itself is the last assistant turn's
    `text_delta` events — `done.text` echoes a torn turn's partial text
    too — with one enclosing ```json fence normalised as pi_answer does.
    A non-zero exit is classified from stderr alone via error_from (the
    Z.ai quota body rides there): assistant text in the stream that
    discusses quotas or resets can never fabricate an outage, and an
    unclassified failure stays a hard error instead of being masked as a
    transient retry."""
    events, unreadable, count = jsonl(raw)
    torn = [number for number in unreadable if number < count]
    if torn:
        # A killed or crashed jcode stops mid-write, so only the last line may be torn.
        raise ProviderError(f"Unreadable jcode output at line {torn[0]} of {count}")
    starts = [event for event in events if event.get("type") == "start"]
    if not starts:
        if returncode:
            raise error_from(err, timezone=timezone)
        raise ProviderError(f"jcode stopped before its start event (exit code {returncode}): "
                            + (err.strip()[-1000:] or "no error output"), transient=True)
    for start in starts:
        if (start.get("provider"), start.get("model")) != (JCODE_PROVIDER_PROFILE, JCODE_WORKER_MODEL):
            # The pinned identity is a hard guard: a run on any other
            # provider or model never answers, whatever its exit code says.
            raise ProviderError(f"jcode ran {start.get('provider')!r}/{start.get('model')!r}; "
                                f"the pinned worker is {JCODE_PROVIDER_PROFILE}/{JCODE_WORKER_MODEL}")
    if returncode:
        if not err.strip():
            # No verdict to classify: a crash or a kill, not a provider error.
            raise ProviderError(f"jcode exited with code {returncode} without reporting an error",
                                transient=returncode < 0)
        raise error_from(err, timezone=timezone)
    ends = [event for event in events if event.get("type") == "message_end"]
    dones = [event for event in events if event.get("type") == "done"]
    stop = ends[-1].get("stop_reason") if ends else None
    if not dones or stop != "stop":
        # Torn stream (stop_reason null, exit 0) or a killed run (no final
        # message_end at all): the worktree is checkpointed, so a retry
        # resumes the stage instead of accepting the partial text.
        raise ProviderError('jcode call incomplete: the final message_end stop_reason is '
                            f"{stop!r}, not \"stop\" (exit code {returncode}): "
                            + (err.strip()[-1000:] or "no error output"), transient=True)
    done = dones[-1]
    if (done.get("provider"), done.get("model")) not in \
            ((JCODE_PROVIDER_PROFILE, JCODE_WORKER_MODEL), (None, None)):
        raise ProviderError(f"jcode's done event reports {done.get('provider')!r}/"
                            f"{done.get('model')!r}; the pinned worker is "
                            f"{JCODE_PROVIDER_PROFILE}/{JCODE_WORKER_MODEL}")
    final_text, buffer = "", []
    for event in events:
        kind = event.get("type")
        if kind == "text_delta" and isinstance(event.get("text"), str):
            buffer.append(event["text"])
        elif kind == "message_end":
            # Only the last assistant turn answers; earlier turns, however
            # much they look like a finished report, are prelude.
            final_text, buffer = "".join(buffer), []
    if buffer:
        # Text kept arriving after the final message_end: a corrupted stream.
        raise ProviderError("jcode streamed assistant text after its final message_end",
                            transient=True)
    answer = final_text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", answer, re.S)
    answer = fenced[1].strip() if fenced and unfence else answer
    if not answer:
        raise ProviderError("jcode finished with an empty answer")
    return answer


def jcode_target(args_text):
    """One line naming what a jcode tool call works on, from the JSON text
    its `tool_input` deltas accumulated to. Complete input is named by its
    command or path as usual; partial mid-stream deltas are shown as the raw
    text accumulated so far."""
    try:
        parsed = json.loads(args_text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return target_of(parsed)
    return " ".join(str(args_text).split())[:200]


def copy_stream(src, dst, activity, on_session=None):
    """Copy jcode's ndjson to the call log verbatim — unlike Pi's JSON mode it
    has no re-sent progress snapshots, so every event is kept exactly once
    (no quadratic logs) — while keeping `activity` current from the stream
    (B1 §1): a tool runs from its `tool_start`, its arguments arrive as
    `tool_input` JSON deltas (reconstructed under the tool's id; the wire
    carries no id on them) through `tool_exec` to `tool_done`, whose
    `output`/`error` ends it — a failed tool does not fail the run. The
    run's `session_id` is recorded the moment the `start` event appears, so
    even a run killed right after keeps a resumable session on record.
    jcode sorts its event keys (`type` routinely last), so each line is
    parsed as JSON, never matched with a type-first regex."""
    running, inputs, pending = {}, {}, None
    saved, session_done = 0.0, False
    for line in src:
        now = time.time()
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "start" and not session_done:
            session_done = True
            if on_session:
                on_session(event.get("session_id"))
        elif kind == "tool_start":
            pending = event.get("id")
            running[pending] = {"id": pending, "tool": event.get("name"),
                                "target": "", "started_at": now}
        elif kind == "tool_input":
            ident = event.get("id") or pending
            if ident in running:
                inputs[ident] = inputs.get(ident, "") + str(event.get("delta") or "")
                running[ident]["target"] = jcode_target(inputs[ident])
        elif kind == "tool_exec":
            # The arguments are complete once execution starts.
            pending = None
        elif kind == "tool_done":
            ident = event.get("id")
            running.pop(ident, None)
            inputs.pop(ident, None)
            pending = None
        if kind in ("tool_start", "tool_input", "tool_exec", "tool_done") \
                or now - saved >= ACTIVITY_INTERVAL:
            save_json(activity, {"running": list(running.values()), "last_output_at": now})
            saved = now
        dst.write(line)
        dst.flush()


def copy_session_file(source, target):
    """Copy one session file without ever following a symlink: the source is
    opened with O_NOFOLLOW (a symlink fails the open itself) and must be a
    regular file, and the target is created fresh and exclusively. A worker
    that replaced a session file with a link at a private host path therefore
    cannot aim the controller's read at it."""
    descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{source} is not a regular session file")
        with os.fdopen(descriptor, "rb") as reader:
            descriptor = None
            try:
                with open(target, "xb") as writer:
                    shutil.copyfileobj(reader, writer)
            except FileExistsError as exc:
                raise ValueError(f"{target} already exists in the fresh session home") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def session_path(scratch, sid):
    """The validated `sessions/<sid>.json` of one jcode call, or None when
    that session was never saved. The id is untrusted worker output and
    the per-call home is worker-writable, so an unsafe id, a symlinked
    home, sessions directory or file, or a path that resolves outside the
    call's sessions directory is refused with a clear error — never by
    following the link — before anything reads or copies the file."""
    if not safe_jcode_session_id(sid):
        raise ValueError(f"Unsafe jcode session id: {sid!r}")
    home = jcode_home_dir(scratch)
    directory = home / "sessions"
    path = directory / f"{sid}.json"
    for part in (home, directory, path):
        if part.is_symlink():
            raise ValueError(f"Refusing the jcode session {path}: {part} is a symlink")
    try:
        resolved = (home.resolve(), directory.resolve(), path.resolve())
    except OSError as exc:
        raise ValueError(f"Cannot resolve the jcode session path {path}: {exc}") from exc
    if resolved != (home, directory, path):
        raise ValueError(f"The jcode session path {path} escapes the call's sessions directory")
    return path if path.is_file() else None


def carry_session(workers, spec, resume):
    """Carry one jcode conversation into this call's fresh isolated home:
    exactly the resumed session's `<sid>.json` plus jcode's rolling
    `<sid>.bak` sibling are copied from the previous call's home — never
    the whole home, never another session, and never across runtimes
    (resume() already refuses a runtime switch). Source and destination
    are re-validated where they are used: the recorded path is untrusted,
    both homes are worker-writable, and every piece must resolve inside
    its call's sessions directory with no symlink anywhere. A missing,
    unsafe or escaping session is a hard failure, never a transient — a
    tampered session must not quietly restart the conversation."""
    previous, recorded = resume.get("from"), resume.get("session")
    sid = safe_jcode_session_id(Path(recorded).stem) if isinstance(recorded, str) else None
    if not sid or not previous or not CALL_ID_RE.fullmatch(str(previous)):
        raise ProviderError(f"The resumed call's jcode session is unusable: {recorded!r}")
    try:
        source = session_path(workers.scratch(previous), sid)
        if source is None:
            raise ValueError(f"call {previous} saved no jcode session {sid}.json to resume")
        backup = source.with_name(f"{sid}.bak")
        if backup.is_symlink():
            raise ValueError(f"Refusing the jcode session backup {backup}: it is a symlink")
        files = [source, *([backup] if backup.is_file() else [])]
        home = jcode_home_dir(workers.scratch(spec["call_id"]))
        destination = home / "sessions"
        if any(part.is_symlink() or part.resolve() != part for part in (home, destination)):
            raise ValueError(f"Refusing the jcode session home {home}: a path is symlinked or escapes scratch")
        destination.mkdir(parents=True, exist_ok=True)
        for origin in files:
            copy_session_file(origin, destination / origin.name)
    except ValueError as exc:
        raise ProviderError(f"Cannot resume the jcode session: {exc}") from exc
    return sid


class JcodeRuntime(Runtime):
    """The optional jcode worker runtime: a headless ndjson run against the
    pinned zai-harness profile, with its whole isolated state inside the
    call's scratch."""

    name = "jcode"
    fixed_identity = {"model": JCODE_WORKER_MODEL, "effort": JCODE_EFFORT}
    confinement = "seatbelt"
    roles = ("worker", "reviewer", "manager")
    manager_json_report = True
    manager_argv_prompt = True
    gate_before_greeting = True
    tool_preflight = None
    supports = {"structured_output": True, "resume": True, "usage": True,
                "drained": True, "memory_extension": False, "empty_tool_selection": True}
    #: jcode has no memory tools: a repair keeps only the read/search set.
    repair_tool_baseline = REPAIR_READ_TOOLS
    #: The account whose quota metadata this runtime's calls record (pi and
    #: jcode share the one Z.ai account).
    quota_provider = "zai"
    #: The reviewer prompt's write-boundary sentence for this runtime.
    reviewer_writable_note = "Only your scratch is writable. "
    #: The role-prompt paragraph naming jcode's real tool surface (B1 §2);
    #: it never mentions the Pi-only memory/mcp/graph tools.
    worker_prompt_note = ("\nWorker runtime: jcode, model glm-5.3-flash at max effort. Tool mapping: "
                          "read→read, write→write, edit→edit, bash→bash; grep, find and ls are all agentgrep "
                          "(grep is literal by default, 'regex': true for patterns; mode 'find' lists file "
                          "names and needs a query unless narrowed by path, glob or type). Pass a short intent on "
                          "every tool call. This runtime has no remember/recall, mcp or graph_query tools.")

    # -- 1. launch ---------------------------------------------------------

    def manager_launch(self, cfg, model, effort, boundary, output, schema, profile,
                       parity=True, mcp_servers=()):
        binary = resolve_jcode_bin(parse_jcode(cfg.jcode))
        return [SANDBOX_EXEC, "-f", str(profile),
                *jcode_command(binary, boundary.folder, ["read", "bash", "edit", "write", "grep"])]

    def launch_profile(self, profile, boundary):
        profile.write_text(boundary.seatbelt())

    def launch_gate(self, cfg, store, surface_overrides=None):
        if inherited_jcode_switches():
            raise ProviderError("Inherited JCODE_* switches are refused")
        binary = resolve_jcode_bin(parse_jcode(cfg.jcode))
        version = manager_jcode_version(binary) if binary else None
        probe = store.meta("jcode_manager_probe") or {}
        if version not in SUPPORTED_JCODE_VERSIONS or not probe.get("ok") or probe.get("version") != version:
            raise ProviderError("jcode manager boundary is not qualified for the installed version; "
                                "run `doctor --sandbox --runtime jcode`")

    def manager_read(self, providers, raw, err, returncode, role, output, call_dir, model):
        return jcode_answer(raw, err, returncode, timezone=providers.cfg.timezone, unfence=False)

    def quota(self, cfg, store):
        raise ProviderError("No quota metadata reader for jcode; use the wake greeting and call errors")

    def launch(self, providers, spec, tools, session, profile, report_only=False):
        try:
            ensure_pinned_jcode_home(spec["jcode"])
            if spec["jcode"].get("home_files"):
                # B4: the selected skills and prompt overlay pinned into
                # this home must be exactly the admitted bytes.
                verify_jcode_home(spec["jcode"]["home"], spec["jcode"]["home_files"])
        except JcodeSetupError as exc:
            raise ProviderError(f"jcode setup failed: {exc}") from exc
        return [SANDBOX_EXEC, "-f", str(profile),
                *jcode_command(spec["jcode"]["bin"], spec["cwd"], tools, resume=session)]

    def prompt_argv(self, cmd, prompt):
        # jcode takes the prompt as its positional argument (B1 §6 verified
        # a 215 KB prompt through argv), never on stdin.
        return [*cmd, prompt]

    def start(self, cmd, cwd, err, env):
        return subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err, text=True, env=env,
                                start_new_session=True)

    def send_prompt(self, proc, prompt):
        """jcode reads the prompt from argv; nothing goes to stdin."""

    # -- 2. confinement ----------------------------------------------------

    def state_roots(self, roots, folder, scratch, grants, integration, report_only):
        """jcode keeps no state in ~/.pi or ~/.jcode: its home, runtime dir,
        temp files and every switch live inside the call's scratch (B1), so
        the caller's generic roots stand — and a repair needs only the
        scratch."""
        return ([scratch] if report_only else roots), [], []

    # -- 3. read -----------------------------------------------------------

    def read(self, proc, out, activity, on_session=None):
        """The jcode stream pump: every ndjson event once, activity from the
        tool events, the session id recorded from the start event."""
        pump = threading.Thread(target=copy_stream, daemon=True,
                                args=(proc.stdout, out, activity, on_session))
        pump.start()
        return pump

    # -- 4. answer ----------------------------------------------------------

    def answer(self, raw, err, returncode, model, timezone=None):
        return jcode_answer(raw, err, returncode, timezone=timezone)

    # -- 5. resume ----------------------------------------------------------

    def session_dir(self, scratch):
        return jcode_home_dir(scratch) / "sessions"

    def resume(self, workers, spec, scratch, record):
        # jcode continues a conversation by session id inside the per-call
        # JCODE_HOME. B3 copies exactly the resumed session (plus jcode's
        # rolling .bak sibling) from the previous call's home into this
        # call's fresh one, validated and symlink-free, and passes only the
        # id: `--resume <sid>`, exactly when the manager resumed the call.
        return self.carry_session(workers, spec, record) if record else None

    def carry_session(self, workers, spec, resume):
        """The validated session copy into this call's fresh home (see
        :func:`carry_session`); WorkerCalls.copy_jcode_session delegates here."""
        return carry_session(workers, spec, resume)

    def session_path(self, scratch, sid):
        """The validated `sessions/<sid>.json` under this scratch's isolated
        home (see :func:`session_path`)."""
        return session_path(scratch, sid)

    def continue_session(self, saved):
        return saved.stem

    def session_file(self, workers, call_id, scratch):
        """The exact session jcode named in its start event —
        `scratch JCODE_HOME/sessions/<sid>.json`, with the id validated and
        the resolved location held inside the call's sessions directory."""
        sid = workers.recorded_session_id(call_id)
        if sid is None:
            return None
        return session_path(scratch, sid)

    # -- worker-path helpers (so no runtime-name branch remains) -----------

    def preflight(self, cfg, effort=None, store=None):
        """The readiness gate before anything is snapshotted or spawned:
        the fixed max effort, no inherited JCODE_* switches, then the
        pinned binary/version/key-file check. Returns the launch facts
        (with the runtime's fixed model and effort), or a needs_setup
        result the caller returns to the manager."""
        if effort not in (None, JCODE_EFFORT):
            raise ValueError("The jcode worker uses fixed max effort")
        injected = inherited_jcode_switches()
        if injected:
            return {"status": "needs_setup",
                    "reason": "Refusing a jcode call with inherited JCODE_* switches: " + ", ".join(injected),
                    "next": "Unset them; the harness pins its own jcode isolation switches"}
        info = jcode_launch_info(parse_jcode(cfg.jcode))
        if info.get("status"):
            return info
        return {**info, "model": JCODE_WORKER_MODEL, "effort": JCODE_EFFORT}

    def pin_spec(self, spec, scratch, setup, resolved, integrations, workers=None):
        """Generate and pin the per-call isolated JCODE_HOME: its
        deterministic config.toml hash is pinned in the spec, and the API
        key itself is never written to the home, the spec or any hashed
        artifact. B4: the pinned selected skills and the deterministic
        prompt overlay are copied from the verified bundle into the
        per-call home, and their hashes pin the call: any later change,
        loss or extra file refuses instead of repairing."""
        home, config_hash = prepare_jcode_home(scratch, setup["settings"])
        spec["jcode"] = {"bin": setup["bin"], "version": setup["version"],
                         "home": str(home), "config_hash": config_hash,
                         "settings": setup["settings"]}
        if resolved:
            spec["jcode"]["home_files"] = integrations.install_jcode_home(home, resolved)

    def launch_env(self, spec, scratch, env):
        """The scrubbed, isolated jcode launch environment (B1 switches).
        Reading the key can only fail if the file changed after the
        pre-flight check; that is a setup failure, not a model error."""
        settings = spec["jcode"]["settings"]
        try:
            api_key = read_api_key(settings["env_file"], settings["api_key_env"])
        except JcodeSetupError as exc:
            raise ProviderError(f"jcode setup failed: {exc}") from exc
        return jcode_environment(scratch, api_key, env)

    def normalize_resume_tools(self, tools):
        """A jcode integration never added memory/mcp tools, so the
        manager's choice is exactly what runs."""
        return tools

    def verify_resume(self, spec, cfg):
        """A jcode conversation may only resume on the configuration and
        executable it was pinned to."""
        pinned = spec["jcode"]
        current = parse_jcode(cfg.jcode)
        if (current != pinned["settings"] or
                str(resolve_jcode_bin(current)) != pinned["bin"]):
            raise ValueError("The jcode configuration/executable changed; start a fresh call")
        ensure_pinned_jcode_home(pinned)

    def resumed_tools(self, requested, integration, target_stage):
        """A jcode integration never added memory/mcp tools, so its
        effective tools are exactly what the manager chose."""
        return requested
