"""Authenticated CLI adapters; no API keys or credential files are read here.

Since item 8a this module is the façade it always was to other modules: the
launch and parsing code lives in ``agent_harness/runtimes/`` — the Pi and
jcode worker adapters (stage 8a-1, ``pi.py``/``jcode.py``), the Claude and
Codex manager adapters (stage 8a-2, ``claude.py``/``codex.py``) and the
shared error classification in ``runtimes/base.py`` — and the delegations
below keep every public name importable. The generic call orchestration
(``invoke``: recording, process plumbing, the shared gates) stays here; the
provider-specific launches, profiles and parsing are the adapters'.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import tempfile
import time
import uuid
from pathlib import Path

from .sandbox import Boundary, config_dir_conflict
from .contract import validate
from . import runtimes
from .runtimes.base import ProviderError, error_from, jsonl, stop_process  # noqa: F401
from .runtimes import claude as _claude_runtime
from .runtimes import codex as _codex_runtime
from .runtimes import jcode as _jcode_runtime
from .runtimes import pi as _pi_runtime

#: Re-exported for the import paths that predate the runtime adapters
#: (items 8a-1/8a-2): the definitions live in ``runtimes/`` now.
from .runtimes.pi import (PI_PROGRESS_RE, PI_WORKER_FLAG_EXCLUSIONS, copy_without_progress,  # noqa: F401
                          pi_errors)
from .runtimes.claude import (MANAGER_SETTINGS, MANAGER_TOOLS, manager_settings)  # noqa: F401
from .runtimes.codex import (DISABLED, EXECUTION_BACKEND, MANAGER_DISABLED,  # noqa: F401
                             MANAGER_DISABLED_FEATURES, MANAGER_FEATURE_PINS,
                             PINNED_MANAGER_DISABLED, codex_answer, manager_surface_overrides)

#: The manager runtimes by supervisor provider name (stage 8a-2): the same
#: adapter instances the registry hands out, so ``CLIProviders`` stays a thin
#: routing façade over ``runtimes.get`` and never owns a launch itself.
_MANAGER_RUNTIMES = {"claude": runtimes.get("claude"), "codex": runtimes.get("codex"),
                     "pi": runtimes.get("pi"), "jcode": runtimes.get("jcode")}


def loads_lenient(text):
    """Parse a model's JSON answer that may be wrapped in prose or a code fence.

    Codex returns bare JSON through --output-schema, but a CLI that hands back the
    assistant's last message returns whatever the model wrote around it. GLM in
    particular prefaces its answer and fences the object.
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("Empty model answer")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.S)
    if fence:
        try:
            return json.loads(fence.group(1))
        except json.JSONDecodeError:
            pass
    # Last resort: the first balanced object, ignoring braces inside strings.
    start = text.find("{")
    while start != -1:
        depth, in_string, escaped = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    raise ValueError(f"No JSON object in model answer (starts: {text[:120]!r})")


# Pi's JSON mode progress snapshots and the worker-flag exclusions live in
# ``runtimes/pi.py`` now; re-exported above for the old import paths. The
# Claude/Codex manager launch surfaces (feature tables, settings payloads,
# the preflight's policy probe) live in ``runtimes/claude.py`` and
# ``runtimes/codex.py``.


# -- the installed Pi package resolver (Stage 5: s5-pi-managed-install) -----

#: The one package name the harness ever launches.
PI_PACKAGE_NAME = "@earendil-works/pi-coding-agent"
#: The self-managed launcher's own version-file rule (its case statement):
#: one line of [0-9A-Za-z._+-] only — not empty, not "." or "..".
PI_MANAGED_VERSION_RE = re.compile(r"[0-9A-Za-z._+-]+\Z")
#: How far above a resolved bin entry an npm-global package.json may sit
#: (the installed layout is <package>/dist/bundle/cli.js — three levels).
PI_PACKAGE_ANCESTOR_LEVELS = 4


class PiPackageError(ValueError):
    """The installed Pi could not be resolved to a package directory: a
    deterministic setup problem (the caller holds with needs_setup), never a
    model or network failure."""


def _pi_package_json(package_dir):
    """The parsed package.json of `package_dir` when it is Pi's own package,
    else None (unreadable, malformed, or a different package name)."""
    try:
        document = json.loads((Path(package_dir) / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) \
        and document.get("name") == PI_PACKAGE_NAME else None


def resolve_pi_package(pi=None):
    """Resolve the installed Pi package for `pi` (default: "pi" on PATH).

    Both installed layouts resolve, realpath'ing every result:

    * ``npm-global`` — the Homebrew/npm global symlink: the bin entry itself
      IS the package's ``dist/bundle/cli.js`` (through any number of links),
      so the nearest ancestor (within PI_PACKAGE_ANCESTOR_LEVELS) carrying
      Pi's own package.json is the package directory and also the read root.
    * ``self-managed`` — Pi's POSIX launcher (``~/.pi/agent/bin/pi``): the
      launcher's own protocol is replayed exactly — read
      ``<agent>/install/current-version`` (one line, the launcher's character
      rule), then ``<agent>/install/releases/<v>/node_modules/.bin/pi`` must
      be executable and link into the package. The read root is the realpath'd
      RELEASE directory (Pi's own code); the launcher, ``current-version``
      and the rest of ``~/.pi`` are never read roots.

    Returns ``{layout, launcher, bundle_entry, package_dir, read_root,
    release_dir, version}`` (``release_dir`` is None for npm-global). Raises
    :class:`PiPackageError` naming the problem on anything else — never a
    guess. Only the install layout is read: the launcher, current-version,
    release directory names and the package's package.json; never auth.json
    or any other file under the agent directory."""
    found = pi if pi is not None else "pi"
    which = shutil.which(found)
    if not which:
        raise PiPackageError(f"the Pi binary is not installed or not executable: {found}")
    launcher = os.path.realpath(Path(which).expanduser())
    entry = Path(launcher)
    if not entry.is_file():
        raise PiPackageError(f"the resolved Pi binary is not a file: {launcher}")
    # npm-global: the entry sits inside the package itself.
    for ancestor in [entry.parent, *entry.parent.parents[:PI_PACKAGE_ANCESTOR_LEVELS - 1]]:
        document = _pi_package_json(ancestor)
        if document is not None:
            package_dir = os.path.realpath(ancestor)
            version = document.get("version")
            return {"layout": "npm-global", "launcher": launcher,
                    "bundle_entry": launcher, "package_dir": package_dir,
                    "read_root": package_dir, "release_dir": None,
                    "version": str(version) if isinstance(version, str) else None}
    # self-managed: replay the launcher's protocol. pi_bin_dir/pi_agent_dir
    # are the launcher's own derivations (dirname twice).
    agent_dir = entry.parent.parent
    current = agent_dir / "install" / "current-version"
    try:
        with current.open("r", encoding="utf-8") as handle:
            line = handle.readline()  # the launcher reads exactly one line
    except OSError as exc:
        raise PiPackageError(f"not a Pi install: no package around {launcher} and no "
                             f"managed version file at {current} ({exc.strerror or exc})") from exc
    version = line[:-1] if line.endswith("\n") else line
    if version in ("", ".", "..") or not PI_MANAGED_VERSION_RE.fullmatch(version):
        raise PiPackageError(f"the managed Pi version file is invalid: {current}")
    release = os.path.realpath(agent_dir / "install" / "releases" / version)
    if not Path(release).is_dir():
        raise PiPackageError(f"the managed Pi release {version} is not installed: {release}")
    release_bin = Path(release) / "node_modules" / ".bin" / "pi"
    if not (release_bin.exists() and os.access(release_bin, os.X_OK)):
        raise PiPackageError(f"the managed Pi executable is missing or not executable: "
                             f"{release_bin}")
    bundle_entry = os.path.realpath(release_bin)
    package = Path(release) / "node_modules" / "@earendil-works" / "pi-coding-agent"
    document = _pi_package_json(package)
    if document is None:
        raise PiPackageError(f"the managed Pi release has no {PI_PACKAGE_NAME} package: "
                             f"{package}")
    return {"layout": "self-managed", "launcher": launcher,
            "bundle_entry": bundle_entry, "package_dir": os.path.realpath(package),
            "read_root": release, "release_dir": release, "version": version}


# The fixed maintenance launch identity (Stage 5 Task 3b-2): the same pinned
# worker model, JSON mode, every discovery surface off, and NO built-in tools
# — the maintenance session works only through its bridge extension.
def pi_maintenance_argv(plan, attempt_dir):
    """The maintenance Pi launch argv from a resolved launch plan.

    argv[0] is the realpath'd NODE and argv[1] the realpath'd Pi bundle entry:
    the profile's PATH never needs a package bin directory, and no symlink
    spelling is ever exec'd. The identity is pinned (--provider zai, --model
    glm-5.3, --thinking max, --mode json --print), every discovery surface is
    off (--no-extensions … --no-approve), the built-in tools are off
    (--no-builtin-tools: no read/bash/edit/write), and the maintenance bridge
    plus any available Ponytail and pi-memory extensions load by explicit path. No credential ever
    appears in argv (it travels as ZAI_API_KEY through the launch env)."""
    return [plan["node"], plan["pi"],
            "--provider", "zai", "--model", "glm-5.3", "--thinking", "max",
            "--mode", "json", "--print",
            "--session-dir", str(Path(attempt_dir) / "sessions"),
            "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes",
            "--no-context-files", "--no-approve", "--no-builtin-tools",
            "-e", plan["maintenance_extension"],
            *(["-e", plan["ponytail_extension"]] if plan["ponytail_extension"] else []),
            *(["-e", plan["pi_memory_extension"]] if plan["pi_memory_extension"] else [])]


# Pi exits before any model call when an extension it was told to load
# cannot even be transpiled/imported (the live gate's measured failure: a
# fixture source produced "Failed to load extension ...: fixture is not
# defined" + the "Start without extensions" hint). That is a deterministic
# setup problem — the worker path's IntegrationError -> failure.kind ==
# "setup" class — so the maintenance run holds needs_setup naming the failed
# resource instead of burning its one transient retry on it.
PI_EXTENSION_FAILURE_RE = re.compile(r'Failed to load extension\s+"([^"]+)"[:\s]*(.+)')


def _pi_setup_failure(err):
    """The (extension, cause) Pi named while dying on an extension load, or
    None when stderr shows no deterministic setup failure."""
    for line in (err or "").splitlines():
        match = PI_EXTENSION_FAILURE_RE.search(line)
        if match:
            return match[1], match[2].strip()
    return None


def maintenance_outcome(raw, err, returncode, model, timezone=None):
    """Classify one maintenance Pi run from its recorded stdout/stderr.

    The worker helpers' rules reused (pi_answer judges failures only from
    what Pi itself reported — never from the conversation, which may discuss
    limits of its own): a failed extension load is the worker setup-failure
    class and holds the task `needs_setup` naming the failed resource (never
    a transient retry), a quota exhaustion is the queue's hold shape
    (``failure.kind == "exhausted"`` with the reset time), a transport
    failure is ``transient`` (one automatic retry), anything else is a hard
    ``pi_error``; success also reports the final agent_end's token usage
    when Pi carried one."""
    setup = _pi_setup_failure(err)
    if setup is not None:
        extension, cause = setup
        return {"status": "held",
                "error": {"kind": "needs_setup",
                          "missing": f"Pi extension {extension[-160:]} failed to load: {cause[-160:]}"}}
    try:
        CLIProviders.pi_answer(raw, err, returncode, model, timezone=timezone)
    except ProviderError as exc:
        if exc.exhausted:
            return {"status": "failed",
                    "failure": {"kind": "exhausted", "reset_at": exc.reset_at,
                                "provider": "zai"},
                    "message": str(exc)}
        if exc.transient:
            return {"status": "failed", "failure": {"kind": "transient"},
                    "message": str(exc)}
        return {"status": "failed", "error": {"kind": "pi_error"}, "message": str(exc)}
    usage = None
    events, _, _ = jsonl(raw)
    ends = [event for event in events if event.get("type") == "agent_end"]
    if ends:
        messages = ends[-1].get("messages") or []
        if messages and isinstance(messages[-1].get("usage"), dict):
            usage = messages[-1]["usage"]
    return {"status": "ok", "usage": usage}

# The Claude/Codex manager launch surfaces (usage-greeting and manager argv,
# feature tables, settings payloads, the metadata preflight and its policy
# probe) live in ``runtimes/claude.py`` and ``runtimes/codex.py`` since stage
# 8a-2, re-exported above for the old import paths.


class CLIProviders:
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.last_denials = []

    def command(self, provider, role, effort, cwd, output, schema, model=None, tools=None, session=None,
                integrations=None):
        """Worker calls and tool-free usage greetings. Managers use manager_command.
        `session` holds Pi's session arguments for a worker whose conversation is
        kept; anything else runs without one. The zai branch delegates to the Pi
        runtime adapter and the greetings to the Claude/Codex manager adapters
        (item 8a); the shared role gates stay in the façade."""
        if provider == "zai":
            return _pi_runtime.pi_command(self.cfg, role, effort, cwd, output, schema,
                                          model, tools, session=session,
                                          integrations=integrations)
        runtime = _MANAGER_RUNTIMES.get(provider)
        if runtime is None:
            raise ProviderError(f"Unsupported provider: {provider}")
        if role == "worker":
            raise ProviderError(f"{provider} worker calls launch through the worker "
                                "runtime adapters (pi, jcode, codex and claude), never "
                                "this legacy command path")
        if role != "quota_probe":
            raise ProviderError(f"Unsupported role for {provider}: {role}")
        return runtime.greeting(self.cfg, effort, cwd, output, schema, model)

    def jcode_command(self, binary, cwd, tools, resume=None):
        """The jcode worker command (plan Part B); the builder itself lives in
        the jcode runtime adapter (item 8a). The caller appends the prompt as
        jcode's positional argument."""
        return _jcode_runtime.jcode_command(binary, cwd, tools, resume)

    def manager_command(self, provider, model, effort, boundary, output, schema, profile,
                        parity=True, mcp_servers=()):
        """A manager the user chose, working in its job's folder inside the boundary
        verified in docs/SANDBOX_NOTES.md: writes only within the boundary, reads and
        the whole network open.

        `parity=True` (Stage 5 Task 1c, option A) launches with full configuration
        parity: the user's configuration, rules and MCP servers load exactly as in
        an interactive session, and only the features the harness rules forbid are
        disabled (MANAGER_DISABLED_FEATURES names each reason). Codex MCP servers,
        plugins and hooks then run with the user's own permissions — the option-A
        consequence the user accepted; the agent_manager permission profile keeps
        confining Codex's own shell/exec tool, and Claude stays inside the Seatbelt
        profile. `parity=False` is the pinned launch jobs recorded before Task 1c
        keep: the fully suppressed argv, byte for byte. The argv itself lives in
        the runtime adapters (item 8a-2): Claude's Seatbelt launch in
        ``runtimes/claude.py``, Codex's native permission profile in
        ``runtimes/codex.py``."""
        runtime = _MANAGER_RUNTIMES.get(provider)
        if runtime is None:
            raise ProviderError(f"Unsupported manager provider: {provider}")
        return runtime.manager_launch(self.cfg, model, effort, boundary, output, schema, profile,
                                      parity=parity, mcp_servers=mcp_servers)

    def manager_tool_preflight(self, provider):
        """Offline launch metadata for a Codex manager: `ready`, the CLI
        `version`, the `execution_backend` the manager launch relies on and an
        actionable `reason` whenever it is not ready (the implementation lives
        in the Codex runtime adapter, item 8a-2, ``runtimes/codex.py``).
        Claude managers keep their existing path and have no preflight; the
        -c/--disable set the policy probe runs is taken from this module so
        the historic patch point keeps working."""
        runtime = _MANAGER_RUNTIMES.get(provider)
        gate = runtime.tool_preflight if runtime is not None else None
        if gate is None:
            raise ProviderError(f"No execution-backend preflight for {provider}; "
                                "only the Codex manager launches a qualified host")
        return gate(self.cfg, self.store, manager_surface_overrides)

    def invoke(self, provider, role, effort, prompt, cwd, schema=None, model=None, tools=None,
               boundary=None, parity=True, mcp_servers=(), _pi_repair=False, _pi_session=None):
        runtime = _MANAGER_RUNTIMES.get(provider)
        json_manager = role == "manager" and getattr(runtime, "manager_json_report", False)
        argv_prompt = json_manager and getattr(runtime, "manager_argv_prompt", False)
        if (provider == "zai" or json_manager) and schema:
            prompt += "\nReturn only one JSON object matching this schema, without Markdown fences:\n" + json.dumps(schema)
        call_id = uuid.uuid4().hex
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "prompt.txt").write_text(prompt)
        schema_file = call_dir / "schema.json" if schema else None
        if schema_file:
            schema_file.write_text(json.dumps(schema))
        output = call_dir / "response.txt"
        env = None
        if role == "manager":
            if runtime is None:
                raise ProviderError(f"Unsupported manager provider: {provider}")
            profile = call_dir / "sandbox.sb"
            # The runtime writes the confinement profile it launches under
            # (Claude's Seatbelt text; Codex confines itself natively).
            runtime.launch_profile(profile, boundary)
            cmd = self.manager_command(provider, model, effort, boundary, output, schema_file,
                                       profile, parity=parity, mcp_servers=mcp_servers)
            if json_manager and not argv_prompt:
                if _pi_session:
                    for flag, value in zip(("--session-dir", "--session-id"), _pi_session):
                        cmd[cmd.index(flag) + 1] = value
                else:
                    _pi_session = tuple(cmd[cmd.index(flag) + 1]
                                        for flag in ("--session-dir", "--session-id"))
            if json_manager and _pi_repair and not argv_prompt:
                tool_index = cmd.index("--tools")
                cmd[tool_index:tool_index + 2] = ["--no-tools"]
            if argv_prompt:
                if _pi_repair:
                    tool_index = cmd.index("--tools")
                    cmd[tool_index:tool_index + 2] = ["--disable-base-tools"]
                cmd.append(prompt)
            env = boundary.env()
            # A8: refuse before Popen when the supervisor's config directory
            # resolves inside a host-private folder the sandbox makes
            # unreadable; the child env inherits CODEX_HOME/CLAUDE_CONFIG_DIR
            # untouched, so this is exactly what the supervisor would see.
            conflict = config_dir_conflict(provider, env, cwd=cwd)
            if conflict:
                variable, config, private = conflict
                raise ProviderError(
                    f"Refusing to launch the {provider} supervisor: {variable} points at "
                    f"{config}, inside {private}, which the sandbox makes unreadable, so the "
                    f"supervisor could not read its own configuration. Start the harness from "
                    f"a session without {variable} (a plain terminal), or point {variable} at "
                    f"a readable folder outside the private one.")
            # The runtime's own readiness gate (Task 3: the Codex manager
            # qualifies its execution backend before the model launches;
            # missing or unknown metadata is a hard configuration error,
            # there is no fallback provider or model). This module's
            # manager_surface_overrides is passed in so the historic patch
            # point governs this gate exactly as it governs
            # manager_tool_preflight.
            runtime.launch_gate(self.cfg, self.store, manager_surface_overrides)
        else:
            cmd = self.command(provider, role, effort, cwd, output, schema_file, model, tools)
        self.last_denials = []
        self.store.event("call_started", call_id=call_id, provider=provider, role=role,
                         effort=effort, model=model, command=cmd, tools=tools)
        proc = None
        pi_config = None
        jcode_scratch = None
        try:
            if argv_prompt:
                from .jcode import (JcodeSetupError, jcode_environment, parse_jcode,
                                    prepare_jcode_home, read_api_key)
                jcode_scratch = Path(tempfile.mkdtemp(prefix="jcode-manager-", dir=boundary.scratch))
                settings = parse_jcode(self.cfg.jcode)
                prepare_jcode_home(jcode_scratch, settings)
                try:
                    key = read_api_key(settings["env_file"], settings["api_key_env"])
                except JcodeSetupError as exc:
                    raise ProviderError(f"jcode setup failed: {exc}") from exc
                env = jcode_environment(jcode_scratch, key, env)
            elif json_manager:
                Path(_pi_session[0]).mkdir(parents=True, exist_ok=True)
                pi_config = Path(tempfile.mkdtemp(prefix="pi-manager-", dir=boundary.scratch))
                source = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi" / "agent"))
                for name in ("auth.json", "models.json"):
                    if (source / name).is_file():
                        shutil.copyfile(source / name, pi_config / name)
                        (pi_config / name).chmod(0o600)
                env["PI_CODING_AGENT_DIR"] = str(pi_config)
                env["PI_CODING_AGENT_SESSION_DIR"] = str(pi_config / "sessions")
            with (call_dir / "stdout.log").open("w") as out, (call_dir / "stderr.log").open("w") as err:
                filtered = provider == "zai" or json_manager
                proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE if filtered else out, stderr=err,
                                        text=True, start_new_session=True, env=env)
                self.store.set_meta("active_process", {"pid": proc.pid, "call_id": call_id})
                pump = None
                if filtered:
                    pump = threading.Thread(target=copy_without_progress, args=(proc.stdout, out), daemon=True)
                    pump.start()
                try:
                    if filtered and not argv_prompt:
                        try:
                            proc.stdin.write(prompt)
                            proc.stdin.close()
                        except BrokenPipeError:
                            pass
                        proc.wait(timeout=self.cfg.call_timeout_seconds)
                    elif argv_prompt:
                        proc.stdin.close()
                        proc.wait(timeout=self.cfg.call_timeout_seconds)
                    else:
                        proc.communicate(prompt, timeout=self.cfg.call_timeout_seconds)
                except subprocess.TimeoutExpired as exc:
                    stop_process(proc)
                    raise ProviderError(f"{provider} timed out; partial output: {call_dir}") from exc
                finally:
                    stop_process(proc)
                    if pump:
                        pump.join(timeout=30)
                        proc.stdout.close()
                    self.store.set_meta("active_process", None)
            raw = (call_dir / "stdout.log").read_text(errors="replace")
            err = (call_dir / "stderr.log").read_text(errors="replace")
            if provider == "zai":
                answer = self.pi_answer(raw, err, proc.returncode, model,
                                        timezone=self.cfg.timezone)
                # A completed call proves the worker account is currently usable.
                self.record_worker_quota(source=f"pi_{role}")
            elif json_manager:
                answer = runtime.manager_read(self, raw, err, proc.returncode, role, output,
                                              call_dir, model)
                if schema:
                    try:
                        validate(loads_lenient(answer), schema)
                    except (ValueError, TypeError) as exc:
                        if _pi_repair:
                            raise ProviderError(f"{provider} manager returned an invalid report after repair: {exc}") from exc
                        self.store.event("manager_report_repair", call_id=call_id, error=str(exc))
                        repair = ("Report-format repair only. Do not continue the work or use tools. "
                                  "Return the same decision as one JSON object matching the schema.\n"
                                  "Previous answer:\n" + answer)
                        return self.invoke(provider, role, effort, repair, cwd, schema=schema,
                                           model=model, boundary=boundary, parity=parity,
                                           mcp_servers=mcp_servers, _pi_repair=True, _pi_session=_pi_session)
                self.record_worker_quota(source=f"{provider}_manager")
            else:
                # The manager runtime reads its own stream (Claude's result
                # message and rate-limit windows, Codex's events and output
                # file), recording quota and boundary denials as today.
                answer = runtime.manager_read(self, raw, err, proc.returncode, role, output, call_dir)
            if not isinstance(answer, str) or not answer.strip():
                raise ProviderError(f"Empty {provider} response; see {call_dir}")
            output.write_text(answer)
            self.store.set_meta("last_call", {"call_id": call_id, "provider": provider, "role": role})
            self.store.event("call_completed", call_id=call_id, provider=provider, role=role)
            return answer
        except BaseException as exc:
            if proc:
                stop_process(proc)
            self.store.event("call_failed", call_id=call_id, error=str(exc))
            if isinstance(exc, OSError):
                raise ProviderError(str(exc)) from exc
            raise
        finally:
            if pi_config is not None:
                shutil.rmtree(pi_config, ignore_errors=True)
            if jcode_scratch is not None:
                shutil.rmtree(jcode_scratch, ignore_errors=True)

    @staticmethod
    def pi_answer(raw, err, returncode, model, timezone=None):
        """The strict Pi answer reader; the implementation lives in the Pi
        runtime adapter (item 8a, ``runtimes/pi.py``). Failures are judged only
        from what Pi reported, never from the conversation."""
        return _pi_runtime.pi_answer(raw, err, returncode, model, timezone=timezone)

    @staticmethod
    def jcode_answer(raw, err, returncode, timezone=None):
        """Strict parsing of one jcode ndjson run against B1's measured event
        contract; the implementation lives in the jcode runtime adapter (item
        8a, ``runtimes/jcode.py``)."""
        return _jcode_runtime.jcode_answer(raw, err, returncode, timezone=timezone)

    @staticmethod
    def codex_answer(raw, err, returncode, timezone=None):
        """Strict parsing of one Codex worker run (item 4a-1); the
        implementation lives in the Codex runtime adapter
        (``runtimes/codex.py``), beside pi_answer and jcode_answer."""
        return _codex_runtime.codex_answer(raw, err, returncode, timezone=timezone)

    def record_worker_quota(self, source, provider="zai"):
        """The worker account's own calls are its usage metadata (Z.ai exposes
        no account endpoint): a completed call clears that account's cooldown.
        It reports no reset time, so none is recorded; a reset found in the
        conversation would belong to whatever the worker was reading. Item
        4a: the codex worker records under the codex account, never the zai
        primary."""
        now = time.time()
        cached = self.store.meta(f"quota_{provider}", {})
        value = {**cached, "reset_at": None, "blocked_until": None,
                 "source": source, "observed_at": now}
        self.store.set_meta(f"quota_{provider}", value)
        self.store.event("quota_refreshed", provider=provider, source=source,
                         reset_at=value["reset_at"], blocked_until=None)
        return value

    def record_claude_events(self, messages):
        """Read the rate-limit windows out of a Claude stream and record them
        as the account's quota metadata; the implementation lives in the
        Claude runtime adapter (item 8a-2, ``runtimes/claude.py``)."""
        return _claude_runtime.record_claude_events(self.store, messages)

    def greet_for_quota(self, provider, model, effort, cwd):
        """Make the configured minimal, tool-free wake call."""
        self.store.event("quota_greeting_started", provider=provider, model=model, effort=effort)
        try:
            runtime = _MANAGER_RUNTIMES.get(provider)
            if getattr(runtime, "gate_before_greeting", False):
                result = self.invoke(provider, "manager", effort, "Hello. Reply with exactly: hello",
                                     cwd, model=model, boundary=Boundary(cwd, cwd), _pi_repair=True)
            else:
                result = self.invoke(provider, "quota_probe", effort,
                                     "Hello. Reply with exactly: hello", cwd, model=model)
            self.store.event("quota_greeting_completed", provider=provider, model=model)
            return result
        except ProviderError as exc:
            self.store.event("quota_greeting_failed", provider=provider, model=model,
                             exhausted=exc.exhausted, reset_at=exc.reset_at, error=str(exc))
            raise

    def quota(self, provider="codex"):
        """Read official account quota metadata: the app-server JSON-RPC read
        for Codex, the configured quota command (or the cached rate-limit
        window) for Claude. The implementations live in the runtime adapters
        (item 8a-2, ``runtimes/codex.py`` and ``runtimes/claude.py``)."""
        runtime = _MANAGER_RUNTIMES.get(provider)
        if runtime is None:
            raise ProviderError(f"No quota metadata reader for {provider}; use the wake greeting, call errors and retry backoff")
        return runtime.quota(self.cfg, self.store)
