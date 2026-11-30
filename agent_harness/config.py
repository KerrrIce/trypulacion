import json
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# The project configuration's path lives in folder.py (item 8b), which the
# pinned graph bundle ships without the rest of the package, so this module
# must not be the one folder.py imports it from. project_config_path (the
# new `.trypulacion/` name, the former `.agent-manager/` while only it exists)
# comes from there the same way.
from .folder import PROJECT_CONFIG_FILE, project_config_path as _project_config_path

EFFORTS = ["low", "medium", "high", "xhigh", "max"]

# Item 8b (NEXT_UPDATE_PLAN): the roles a profile configures — the manager,
# the worker and the independent reviewer. The old keys (`supervisor`,
# `failover`, `worker_*`, `worker_runtime`, `review_backend`, `ocr_*`) are
# still read and mapped; a `roles` key wins per key, and with no `roles`
# section the legacy keys still map into the effective roles.
ROLE_NAMES = ("manager", "worker", "reviewer")
#: The keys each role accepts in a `roles` section and in a project file
#: (partial entries merge per key; `fallback` may also be null).
ROLE_KEYS = {
    "manager": ("runtime", "model", "effort", "fallback"),
    "worker": ("runtime", "provider", "model", "effort", "fallback"),
    "reviewer": ("runtime", "provider", "model", "effort", "fallback"),
}
#: The keys a fallback entry must carry in full (a different account than its
#: primary; item 4 uses the worker one, the manager one is today's failover).
FALLBACK_KEYS = ("runtime", "model", "effort")
#: OCR is a reviewer backend, not a `runtimes/` adapter: the reviewer role
#: accepts it beside the registered reviewer runtimes.
REVIEWER_BACKENDS = ("ocr",)
#: OCR's own effort presets: an OCR reviewer effort must be one of these on
#: every path (a fragment, the merged whole, the light merged identity).
OCR_EFFORTS = ("low", "medium", "high")
#: The runtimes on the worker's one Z.ai account: a worker fallback naming
#: either under the other is same-account and refused.
WORKER_ACCOUNT_RUNTIMES = ("pi", "jcode")
#: The project-level configuration file is PROJECT_CONFIG_FILE (imported
#: above from folder.py; the former `.agent-manager/config.json` is read while
#: only it exists): optional, may set only `roles`, and is read-only
#: for workers (Folder.protected denies writes).

# Pi's built-in tool vocabulary for POSIX hosts; the manager grants a subset of
# these to every dispatched worker. `powershell` is deliberately excluded.
WORKER_TOOLS = ["read", "write", "edit", "grep", "find", "ls", "bash"]
MEMORY_TOOLS = ["remember", "recall"]
MCP_TOOLS = ["mcp"]
# The one read-only graph tool a selected `harness:graphify-query` assignment
# adds. It is admitted only through that selection, never requested directly.
GRAPH_TOOLS = ["graph_query"]

# Executable and package names the manager may request. They are only ever used
# as single argv elements of a fixed installer command, never as shell strings.
BINARY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
PACKAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+@/-]{0,79}")


SUPERVISOR_PROVIDERS = ("claude", "codex", "pi", "jcode")
# Item 1 (NEXT_UPDATE_PLAN): the Claude Code manager's background wait ends
# this many seconds in (before its 1-hour prompt cache expires; exit 2, call
# still running), so the manager answers one line and re-arms the same wait.
MANAGER_CACHE_REFRESH_SECONDS = 3480


def check_supervisor(spec, name, allow_cli_default=False):
    """A supervisor the user chose: any model and effort their account accepts.
    Nothing is pinned here; intake greets the model to prove it is usable."""
    if not isinstance(spec, dict) or set(spec) != {"provider", "model", "effort"}:
        raise ValueError(f"{name} must be {{\"provider\", \"model\", \"effort\"}}")
    if spec["provider"] not in SUPERVISOR_PROVIDERS:
        raise ValueError(f"{name} provider must be one of {SUPERVISOR_PROVIDERS}")
    for key in ("model", "effort"):
        if allow_cli_default and spec[key] is None:
            continue
        if not isinstance(spec[key], str) or not spec[key].strip() or any(ch.isspace() or ch in "\"'" for ch in spec[key]):
            raise ValueError(f"{name} {key} must be a plain non-empty identifier")
    return spec


def parse_supervisor(text):
    """`provider:model:effort`, as written on the command line."""
    parts = text.split(":")
    if len(parts) != 3:
        raise ValueError(f"Expected provider:model:effort, got {text!r}")
    return check_supervisor(dict(zip(("provider", "model", "effort"), parts)), "Supervisor")


def _plain_identifier(value):
    """A model or provider id exactly as check_supervisor accepts one."""
    return (isinstance(value, str) and bool(value.strip())
            and not any(ch.isspace() or ch in "\"'" for ch in value))


def _runtimes_for_role(role):
    """The registered runtimes that may serve `role` (item 8b: adapters carry
    a role list). Imported lazily — runtimes imports jcode, which imports this
    module for BINARY_RE."""
    from .runtimes import get, names
    return {name for name in names() if role in get(name).roles}


def _allowed_runtimes(role):
    allowed = _runtimes_for_role(role)
    if role == "reviewer":
        allowed = allowed | set(REVIEWER_BACKENDS)
    return allowed


def legacy_ocr_configured(cfg):
    keys = set(getattr(cfg, "config_keys", ()) or ())
    return (getattr(cfg, "review_backend", None) == "ocr" or
            (getattr(cfg, "review_backend", None) is None and
             (bool(keys & {"ocr_model", "ocr_effort"}) or
              (not keys and (getattr(cfg, "ocr_model", None) is not None or
                             getattr(cfg, "ocr_effort", "high") != "high")))))


def check_role_fragment(role, fragment, where="roles", fallback=False):
    """One `roles.<role>` entry (item 8b): partial is fine, every present key
    is validated, and `where` names the configuration in errors (the section
    itself, or the project file's path). A fallback entry must be complete —
    runtime, model and effort — because it is one key, not a merge of keys."""
    if role not in ROLE_NAMES:
        raise ValueError(f"{where} names the unknown role {role!r}; the roles are: "
                         + ", ".join(ROLE_NAMES))
    if not isinstance(fragment, dict) or not fragment:
        raise ValueError(f"{where}.{role} must be a non-empty object")
    unknown = set(fragment) - set(ROLE_KEYS[role])
    if unknown:
        raise ValueError(f"{where}.{role} has unknown keys: {', '.join(sorted(unknown))}; "
                         f"the accepted keys are: {', '.join(ROLE_KEYS[role])}")
    if "runtime" in fragment:
        # A primary runtime must be registered for the role. A manager
        # fallback is the headless failover. Worker and reviewer fallbacks
        # must be worker runtimes; check_effective_roles guards the account.
        allowed = (_allowed_runtimes(role) if not fallback or role == "manager"
                   else _allowed_runtimes("worker"))
        if fragment["runtime"] not in allowed:
            raise ValueError(f"{where}.{role}.runtime must be one of {sorted(allowed)}; "
                             f"got {fragment['runtime']!r}")
    if "provider" in fragment and not _plain_identifier(fragment["provider"]):
        raise ValueError(f"{where}.{role}.provider must be a plain non-empty identifier")
    if "model" in fragment and not _plain_identifier(fragment["model"]):
        raise ValueError(f"{where}.{role}.model must be a plain non-empty identifier")
    if "effort" in fragment:
        # The manager is the user's chosen supervisor: any effort the account
        # accepts (check_supervisor's rule). The worker and reviewer runtimes
        # take one of the harness's thinking levels.
        if role == "manager":
            if not _plain_identifier(fragment["effort"]):
                raise ValueError(f"{where}.{role}.effort must be a plain non-empty identifier")
        elif fragment["effort"] not in EFFORTS:
            raise ValueError(f"{where}.{role}.effort must be one of {EFFORTS}")
        elif (role == "reviewer" and fragment.get("runtime") in REVIEWER_BACKENDS
              and fragment["effort"] not in OCR_EFFORTS):
            # OCR's presets only, on this path too: the fragment itself pins
            # the reviewer to OCR (the merged whole and the light identity
            # check the combinations of layers).
            raise ValueError(f"{where}.{role}.effort must be one of {', '.join(OCR_EFFORTS)} "
                             "(OCR's presets) when the reviewer runs on OCR")
    if "fallback" in fragment and fragment["fallback"] is not None:
        fallback = fragment["fallback"]
        if isinstance(fallback, dict):
            if "fallback" in fallback:
                # One level only: the recursion below validates a fallback
                # with every role key, so without this refusal a nested
                # `fallback` would validate and be stored.
                raise ValueError(f"{where}.{role}.fallback.fallback must not be set; "
                                 "a fallback is one level only")
            # Unknown keys are named first, whichever else is wrong with the
            # entry (the recursion below would report them against the
            # fallback's own `where` otherwise).
            unknown = set(fallback) - set(ROLE_KEYS[role])
            if unknown:
                raise ValueError(f"{where}.{role}.fallback has unknown keys: "
                                 + ", ".join(sorted(unknown))
                                 + f"; the accepted keys are: {', '.join(ROLE_KEYS[role])}")
        if not isinstance(fallback, dict) or not set(FALLBACK_KEYS) <= set(fallback):
            raise ValueError(f"{where}.{role}.fallback must be null or name "
                             + ", ".join(FALLBACK_KEYS) + " (and another account)")
        check_role_fragment(role, fallback, f"{where}.{role}.fallback", fallback=True)
    return fragment


def check_roles_section(roles, where="roles"):
    """A whole `roles` section: role names from ROLE_NAMES, each entry a valid
    fragment (validation of the merged whole happens in check_effective_roles,
    because old keys contribute defaults too)."""
    if not isinstance(roles, dict):
        raise ValueError(f"{where} must be an object mapping roles to their settings")
    for role, fragment in roles.items():
        check_role_fragment(role, fragment, where)
    return roles


def check_effective_roles(roles, where="roles"):
    """The merged whole (item 8b): every runtime registered for its role, the
    worker on the one Z.ai account Pi and jcode share, efforts the runtimes
    accept, and every fallback on a different account than its primary."""
    for role in ROLE_NAMES:
        entry = roles.get(role)
        if not isinstance(entry, dict):
            raise ValueError(f"{where}.{role} is missing")
        allowed = _allowed_runtimes(role)
        if entry.get("runtime") not in allowed:
            raise ValueError(f"{where}.{role}.runtime must be one of {sorted(allowed)}; "
                             f"got {entry.get('runtime')!r}")
        if entry.get("model") is not None and not _plain_identifier(entry.get("model")):
            raise ValueError(f"{where}.{role}.model must be a plain non-empty identifier")
        if role == "manager":
            if entry.get("effort") is not None and not _plain_identifier(entry.get("effort")):
                raise ValueError(f"{where}.{role}.effort must be a plain non-empty identifier")
        elif entry.get("effort") is not None and entry.get("effort") not in EFFORTS:
            raise ValueError(f"{where}.{role}.effort must be one of {EFFORTS}")
    if roles["worker"].get("provider") != "zai":
        raise ValueError(f'{where}.worker.provider must be "zai" (the one account '
                         "the Pi and jcode runtimes share)")
    reviewer = roles["reviewer"]
    if reviewer["runtime"] in REVIEWER_BACKENDS and reviewer["model"] is None:
        raise ValueError(f"{where}.reviewer.model must name an OCR model")
    if reviewer["runtime"] in REVIEWER_BACKENDS and reviewer["effort"] not in OCR_EFFORTS:
        raise ValueError(f"{where}.reviewer.effort must be one of {', '.join(OCR_EFFORTS)} "
                         "(OCR's presets) when the reviewer runs on OCR")
    for role in ROLE_NAMES:
        entry, fallback = roles[role], roles[role].get("fallback")
        if fallback is None:
            continue

        def account(runtime):
            """One runtime's account, spelled exactly as the cooldown keys
            write it (item 4a): the one Z.ai account pi and jcode share, the
            runtime itself for any other (a codex worker is the Codex
            account)."""
            return "zai" if runtime in (*WORKER_ACCOUNT_RUNTIMES, "ocr") else runtime

        if account(fallback["runtime"]) == account(entry["runtime"]):
            raise ValueError(f"{where}.{role}.fallback must use a different account than "
                             f"{where}.{role} (a drained account cannot stand in for itself)")
    return roles


def _resolve_roles(cfg, project_path, project_roles, overrides):
    """The one roles resolver (item 8b). Returns ``(roles, sources)``: the
    effective values and, per role and key, where each came from — ``"default"``,
    the global config.json's path, the project config.json's path, or ``"flag"``.
    Layers, lowest to highest: the old keys' values, the global `roles` section,
    the project file's `roles`, call-time flag overrides. jcode keeps its pinned
    glm-5.3-flash/max identity whichever layer named a model, and a Pi
    reviewer's defaults follow the effective worker (the pre-8b setup)."""
    # getattr: recorded configs and test doubles predate the roles key.
    roles_section = getattr(cfg, "roles", None)
    layers = []
    if isinstance(roles_section, dict) and roles_section:
        layers.append((str(getattr(cfg, "config_path", "") or "roles"), roles_section))
    if project_roles:
        layers.append((str(project_path), project_roles))
    if overrides:
        layers.append(("flag", overrides))
    global_keys = set(getattr(cfg, "config_keys", ()) or ())
    global_source = str(getattr(cfg, "config_path", "") or "global profile")

    def pick(role, key, old_value=None, old_key=None):
        """(value, source): a layer's fragment wins per key; an old key set in
        the global file carries its path, else the value is the default."""
        for source, fragments in reversed(layers):
            fragment = (fragments or {}).get(role)
            if isinstance(fragment, dict) and key in fragment:
                return fragment[key], source
        if old_key and old_key in global_keys:
            return old_value, global_source
        return old_value, "default"

    values, sources = {}, {}

    def record(role, key, value, source):
        values.setdefault(role, {})[key] = value
        sources.setdefault(role, {})[key] = source

    # The worker first: its runtime decides the pinned identity, and the
    # reviewer's defaults follow it.
    def detected_runtime():
        from .jcode import parse_jcode
        binaries = (("claude", cfg.claude_bin), ("codex", cfg.codex_bin),
                    ("pi", cfg.pi_bin), ("jcode", parse_jcode(cfg.jcode)["bin"]))
        for name, binary in binaries:
            if shutil.which(binary):
                return name
        raise ValueError("No supported CLI found on PATH; install one of: claude, codex, pi, jcode and put its executable on PATH")

    def identity_configured(role, legacy_keys):
        return (bool(global_keys & set(legacy_keys)) or
                any(bool(set((fragments or {}).get(role, {})) & {"runtime", "provider", "model", "effort"})
                    for _, fragments in layers))

    worker_configured = (identity_configured("worker", ("worker_runtime", "worker_provider", "worker_model", "worker_effort")) or
                         cfg.worker_runtime is not None or cfg.worker_model is not None or cfg.worker_effort is not None)
    runtime, source = pick("worker", "runtime", cfg.worker_runtime, "worker_runtime")
    if runtime is None:
        runtime = "pi" if worker_configured else detected_runtime()
    record("worker", "runtime", runtime, source)
    record("worker", "provider",
           *pick("worker", "provider", cfg.worker_provider, "worker_provider"))
    if runtime == "jcode":
        from .jcode import JCODE_EFFORT, JCODE_WORKER_MODEL
        # jcode keeps its pinned identity (item 8b): whatever model or effort a
        # layer named, this runtime runs glm-5.3-flash at max.
        record("worker", "model", JCODE_WORKER_MODEL, "default")
        record("worker", "effort", JCODE_EFFORT, "default")
    else:
        record("worker", "model", *pick("worker", "model", cfg.worker_model or ("glm-5.3" if worker_configured else None), "worker_model"))
        record("worker", "effort", *pick("worker", "effort", cfg.worker_effort or ("max" if worker_configured else None), "worker_effort"))
    record("worker", "fallback", *pick("worker", "fallback"))

    manager_configured = (identity_configured("manager", ("supervisor",)) or
                          cfg.supervisor["provider"] is not None)
    manager_runtime, manager_source = pick("manager", "runtime", cfg.supervisor["provider"], "supervisor")
    record("manager", "runtime", manager_runtime or ("claude" if manager_configured else detected_runtime()), manager_source)
    if values["manager"]["runtime"] == "jcode":
        from .jcode import JCODE_EFFORT, JCODE_WORKER_MODEL
        record("manager", "model", JCODE_WORKER_MODEL, "default")
        record("manager", "effort", JCODE_EFFORT, "default")
    else:
        record("manager", "model", *pick("manager", "model", cfg.supervisor["model"] or ("claude-opus-5-5" if manager_configured else None), "supervisor"))
        record("manager", "effort", *pick("manager", "effort", cfg.supervisor["effort"] or ("xhigh" if manager_configured else None), "supervisor"))
    old_failover = ({"runtime": cfg.failover["provider"], "model": cfg.failover["model"],
                     "effort": cfg.failover["effort"]} if cfg.failover else None)
    record("manager", "fallback", *pick("manager", "fallback", old_failover, "failover"))

    # The reviewer: its runtime picks where the identity comes from — OCR's own
    # keys, the jcode pin, or the effective worker a Pi reviewer follows today.
    # (The registry import stays lazy: runtimes imports jcode, which imports
    # this module for BINARY_RE.)
    from .runtimes import get
    reviewer_configured = identity_configured("reviewer", ("review_backend", "ocr_model", "ocr_effort"))
    runtime, source = pick("reviewer", "runtime")
    if runtime is None:
        if legacy_ocr_configured(cfg):
            runtime = REVIEWER_BACKENDS[0]
            source = global_source if "review_backend" in global_keys else "default"
        elif cfg.review_backend == "pi":
            runtime, source = "pi", global_source if "review_backend" in global_keys else "default"
        elif reviewer_configured and (not worker_configured or values["worker"]["runtime"] == "codex"):
            runtime, source = "pi", "default"
        elif "reviewer" in get(values["worker"]["runtime"]).roles:
            runtime = values["worker"]["runtime"]
            source = sources["worker"]["runtime"]
        else:
            runtime = "pi"
            source = "default"
    ocr_disabled = False
    if runtime in REVIEWER_BACKENDS:
        from .plugins import resolve_plugins
        root = project_path.parent.parent if project_path else None
        if not resolve_plugins(cfg, root)["ocr"]["enabled"]:
            runtime, source = "pi", "plugin disabled"
            ocr_disabled = True
    record("reviewer", "runtime", runtime, source)
    if runtime in REVIEWER_BACKENDS:
        record("reviewer", "model", *pick("reviewer", "model", cfg.ocr_model or ("glm-5.3" if legacy_ocr_configured(cfg) else None), "ocr_model"))
        record("reviewer", "effort", *pick("reviewer", "effort", cfg.ocr_effort, "ocr_effort"))
    elif runtime == "jcode":
        from .jcode import JCODE_EFFORT, JCODE_WORKER_MODEL
        record("reviewer", "model", JCODE_WORKER_MODEL, "default")
        record("reviewer", "effort", JCODE_EFFORT, "default")
    else:
        model, model_source = (None, "default") if ocr_disabled else pick("reviewer", "model")
        if model is None and runtime == values["worker"]["runtime"]:
            # No layer set one and the Pi reviewer follows the worker (its own
            # runtime): the worker's identity is the reviewer's, as today.
            model, model_source = values["worker"]["model"], sources["worker"]["model"]
            if model is None and reviewer_configured and runtime == "pi":
                model, model_source = "glm-5.3", "default"
        elif model is None:
            if runtime != "pi":
                # A reviewer runtime that runs its own models (claude, item
                # 8c-1) must be named with one: the legacy Pi keys never
                # apply to a runtime Pi cannot run, and a wrong default would
                # only fail at launch.
                raise ValueError(f"roles.reviewer.model must name a model the "
                                 f"{runtime} reviewer runtime runs; the Pi defaults "
                                 "never apply to it")
            # The reviewer runtime differs from the worker runtime (a codex
            # worker leaves the reviewer on pi): the reviewer's identity then
            # comes from the legacy Pi keys — never the other runtime's model,
            # which Pi cannot run.
            model = cfg.worker_model or ("glm-5.3" if reviewer_configured else None)
            model_source = global_source if "worker_model" in global_keys else "default"
        record("reviewer", "model", model, model_source)
        effort, effort_source = (None, "default") if ocr_disabled else pick("reviewer", "effort")
        if effort is None and runtime == values["worker"]["runtime"]:
            effort, effort_source = values["worker"]["effort"], sources["worker"]["effort"]
            if effort is None and reviewer_configured and runtime == "pi":
                effort, effort_source = "max", "default"
        elif effort is None:
            if runtime != "pi":
                raise ValueError(f"roles.reviewer.effort must be named when the reviewer "
                                 f"runs on {runtime}; the Pi defaults never apply to it")
            effort = cfg.worker_effort or ("max" if reviewer_configured else None)
            effort_source = global_source if "worker_effort" in global_keys else "default"
        record("reviewer", "effort", effort, effort_source)

    reviewer_fallback, reviewer_source = pick("reviewer", "fallback")
    if reviewer_fallback is not None or reviewer_source != "default":
        record("reviewer", "fallback", reviewer_fallback, reviewer_source)

    roles = {role: values[role] for role in ROLE_NAMES}
    check_effective_roles(roles)
    return roles, {role: sources[role] for role in ROLE_NAMES}


def resolve_roles(cfg, project_root=None, overrides=None):
    """The effective roles with their sources (item 8b): `config show` prints
    them, and `start` resolves a call's roles the same way. `project_root` is
    the project's repository root (its `.trypulacion/config.json` joins the
    merge, or the former `.agent-manager/config.json` while only it exists);
    `overrides` are call-time flag fragments such as
    ``{"worker": {"runtime": "jcode"}}``."""
    project_path = project_config_path(project_root) if project_root else None
    project_roles = load_project_roles(project_path) if project_path else {}
    return _resolve_roles(cfg, project_path, project_roles, overrides)


def effective_roles(cfg, project_root=None, overrides=None):
    """The effective roles, values only — the one resolver every reader of the
    worker/manager/reviewer identity goes through (item 8b)."""
    return resolve_roles(cfg, project_root=project_root, overrides=overrides)[0]


def wake_greeting(cfg, project_root=None):
    """The wake greeting follows the effective primary worker (item 8b) on
    its runtime's own account (item 4a, review f6257f67cae6): pi and jcode
    share the one Z.ai account and greet through Pi with the Pi identity on
    it; the codex and claude workers greet through their own CLIs' tool-free
    usage greetings with the resolved worker model — the same account key
    every cooldown writer and reader uses, so the greeting can never report
    (or retire) another account's window. `project_root` applies the
    project's roles like every other reader; the wake_probe_* keys must
    match."""
    from .gate import worker_account
    worker = effective_roles(cfg, project_root=project_root)["worker"]
    provider = worker_account(cfg, project_root=project_root)
    if provider in ("codex", "claude") or worker["runtime"] == "pi":
        # The codex and claude workers greet through their own CLIs with the
        # resolved worker model (item 4a / item 8c-1) — the same account key
        # every cooldown writer and reader uses, so the greeting can never
        # report (or retire) another account's window.
        model = worker["model"]
    else:
        model = worker_runtime_identities(cfg, project_root)["pi"]["model"]
    result = {"provider": provider, "model": model, "effort": cfg.wake_probe_effort}
    if worker["runtime"] == "jcode" and model is None and not shutil.which(cfg.pi_bin):
        result["skip"] = "Wake usage probe skipped: Pi is not installed for the jcode account"
    return result


def supervisor_specs(cfg, roles=None, project_root=None):
    """The manager role in the supervisor/failover shape the headless engine,
    `chosen_supervisor` and doctor read: manager.runtime is the provider, so
    the pair is exactly the old supervisor/failover with the effective values
    (the project's roles included when a folder is known)."""
    manager = (roles or effective_roles(cfg, project_root=project_root))["manager"]
    supervisor = {"provider": manager["runtime"], "model": manager["model"],
                  "effort": manager["effort"]}
    fallback = manager["fallback"]
    failover = ({"provider": fallback["runtime"], "model": fallback["model"],
                 "effort": fallback["effort"]} if fallback else None)
    if failover and failover["provider"] == "jcode":
        from .jcode import JCODE_EFFORT, JCODE_WORKER_MODEL
        failover.update(model=JCODE_WORKER_MODEL, effort=JCODE_EFFORT)
    return supervisor, failover


def worker_runtime_identities(cfg, project_root=None):
    """The identity each worker runtime runs (the manager's runtimes table):
    the resolved worker values — the roles layers' model and effort for pi
    (the project file included), whichever runtime the worker itself runs on
    — and jcode's pinned glm-5.3-flash/max."""
    _, pick = _light_layers(cfg, project_root)
    pi = {"model": pick("worker", "model", getattr(cfg, "worker_model", "glm-5.3")),
          "effort": pick("worker", "effort", getattr(cfg, "worker_effort", "max"))}
    if isinstance(cfg, Config):
        roles, sources = resolve_roles(cfg, project_root=project_root)
        worker = roles["worker"]
        if worker["runtime"] != "jcode":
            pi = {"model": worker["model"], "effort": worker["effort"]}
        elif cfg.worker_runtime is not None or sources["worker"]["runtime"] != "default":
            pi = {"model": pi["model"] or "glm-5.3", "effort": pi["effort"] or "max"}
    from .jcode import JCODE_EFFORT, JCODE_WORKER_MODEL
    return {"pi": pi, "jcode": {"model": JCODE_WORKER_MODEL, "effort": JCODE_EFFORT}}


def _light_layers(cfg, project_root=None):
    """(layers, pick) for the light readers: the roles section and the
    project file, project over global, per key. Deliberately partial-config
    safe (test doubles, recorded profiles) — everything is read through
    getattr with the pre-8b defaults."""
    roles_section = getattr(cfg, "roles", None)
    project_path = project_config_path(project_root) if project_root else None
    project_roles = load_project_roles(project_path) if project_path else {}
    layers = [project_roles, roles_section if isinstance(roles_section, dict) else {}]

    def pick(role, key, default):
        for fragments in layers:
            entry = (fragments or {}).get(role)
            if isinstance(entry, dict) and key in entry:
                return entry[key]
        return default

    return layers, pick


def review_backend_of(cfg, project_root=None):
    """The review backend a new review uses (item 8b): "ocr" when the
    effective reviewer runs on OCR, "pi" otherwise (the reviewer CLI runtime
    itself comes from the reviewer role). Deliberately light — it reads only
    the reviewer's runtime, so a partial config object (a test double, a
    recorded profile) answers without the whole roles surface."""
    layers, pick = _light_layers(cfg, project_root)
    plugin_settings = getattr(cfg, "plugins", None) or {}
    project = load_project_config(project_config_path(project_root)) if project_root else {}
    project_setting = project.get("plugins", {}).get("ocr", {})
    switch = project_setting.get("enabled", plugin_settings.get("ocr", {}).get("enabled"))
    if switch is False:
        return "pi"
    runtime = pick("reviewer", "runtime", None)
    if runtime:
        return "ocr" if runtime in REVIEWER_BACKENDS else "pi"
    backend = getattr(cfg, "review_backend", "pi")
    if legacy_ocr_configured(cfg):
        return "ocr"
    runtime = getattr(cfg, "worker_runtime", "pi")  # a Pi reviewer follows the worker
    return "ocr" if runtime in REVIEWER_BACKENDS else "pi"


def ocr_reviewer_identity(cfg, project_root=None):
    """The reviewer identity an OCR run uses (item 8b): the reviewer role
    merged per key like the main resolver (the project file over the global
    roles, so a higher layer's model or effort applies without repeating the
    runtime) when the effective reviewer runs on OCR, else the ocr_* keys,
    today's values. A roles layer pinning the reviewer to pi or jcode wins
    over an old `review_backend` of ocr — the reviewer is that runtime — and
    an OCR run asked for directly then keeps today's ocr_* identity: a Pi
    reviewer's model and effort are never pinned as the OCR identity. The
    effort must be one of OCR's presets whichever way it was built. Light
    like review_backend_of, for the same partial-config reasons."""
    _, pick = _light_layers(cfg, project_root)
    runtime = pick("reviewer", "runtime", None)
    if runtime in REVIEWER_BACKENDS or (runtime is None and legacy_ocr_configured(cfg)):
        model = pick("reviewer", "model", getattr(cfg, "ocr_model", None) or ("glm-5.3" if legacy_ocr_configured(cfg) else None))
        effort = pick("reviewer", "effort", getattr(cfg, "ocr_effort", "high"))
        effort_key = "roles.reviewer.effort"
    else:
        model, effort = getattr(cfg, "ocr_model", "glm-5.3"), getattr(cfg, "ocr_effort", "high")
        effort_key = "ocr_effort"
    if effort not in OCR_EFFORTS:
        raise ValueError(f"{effort_key} must be one of {', '.join(OCR_EFFORTS)} "
                         f"(OCR's presets) when the reviewer runs on OCR; got {effort!r}")
    return {"runtime": REVIEWER_BACKENDS[0], "model": model, "effort": effort}


def project_config_path(root):
    """`<root>/.trypulacion/config.json` — the project-level configuration
    (item 8b), where `root` is the project's repository root; the former
    `<root>/.agent-manager/config.json` while only it exists (folder.project_path)."""
    return _project_config_path(root)


def project_root_of(folder):
    """The project's repository root for a folder inside one (the folder
    itself otherwise): where the project configuration lives."""
    folder = Path(folder).expanduser()
    try:
        result = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"],
                                text=True, capture_output=True)
    except OSError:
        return folder.resolve()
    if result.returncode or not result.stdout.strip():
        return folder.resolve()
    return Path(result.stdout.strip()).resolve()


def load_project_config(path):
    """The `roles` a project file contributes (item 8b): `{}` when the file is
    absent. Only `roles` is accepted — binary paths, grants, `memory_dir` and
    `notify_command` stay global-only — and anything else, or an unreadable
    file, is a configuration error naming the key and the file."""
    path = Path(path)
    if not path.exists():
        return {}
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"The project configuration {path} is not readable JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"The project configuration {path} must be a JSON object")
    unknown = set(document) - {"roles", "plugins"}
    if unknown:
        raise ValueError(f"The project configuration {path} may set only roles; "
                         f"unexpected keys: {', '.join(sorted(unknown))}")
    roles = document.get("roles") or {}
    check_roles_section(roles, where=str(path))
    from .plugins import check_plugins
    check_plugins(document.get("plugins", {}), project=True)
    return document


def load_project_roles(path):
    return load_project_config(path).get("roles", {})


@dataclass
class Config:
    profile: str = "manager"
    timezone: str = "Asia/Shanghai"
    codex_bin: str = "codex"
    claude_bin: str = "claude"
    pi_bin: str = "pi"
    # The default supervisor for new jobs and the one it fails over to when its
    # account is drained. Both are the user's choice; jobs may override them.
    supervisor: dict = field(default_factory=lambda: {"provider": None, "model": None, "effort": None})
    failover: dict | None = None
    # Unset identities use an installed CLI's own defaults. jcode's fixed
    # identity lives in jcode.py; fallbacks are configured in roles.
    worker_model: str | None = None
    worker_effort: str | None = None
    worker_provider: str = "zai"
    worker_runtime: str | None = None
    # Optional strict jcode section (bin/env_file/api_key_env/base_url); null
    # means the documented defaults. Validated by jcode.parse_jcode; the key
    # file itself is only ever read for the one configured variable.
    jcode: dict | None = None
    wake_probe_provider: str = "zai"
    wake_probe_model: str | None = None
    wake_probe_effort: str | None = None
    claude_metadata_probe_model: str | None = None
    claude_metadata_probe_effort: str | None = None
    quota_limit_id: str = "codex"
    codex_reset_at: str | None = None
    claude_reset_at: str | None = None
    zai_reset_at: str | None = None
    claude_quota_command: list[str] | None = None
    quota_retry_seconds: int = 300
    claude_retry_seconds: int = 1800
    worker_retry_seconds: int = 1800
    call_timeout_seconds: int = 7200
    # Item 1: the Claude manager's wait bound above; null turns the refresh
    # off and keeps the plain 7200 s wait.
    manager_cache_refresh_seconds: int | None = MANAGER_CACHE_REFRESH_SECONDS
    # One stage check command may run this long before the harness kills it.
    check_timeout_seconds: int = 1800
    # Automatic fix rounds a loop or the headless workflow uses before the
    # manager is needed again (0 disables them; 5 is the plan's maximum).
    auto_fix_rounds: int = 2
    # A worker tool running this long is flagged for the manager's attention.
    tool_attention_seconds: int = 900
    # After a transient failure (a dropped connection), the call waits this many
    # seconds and continues the same conversation; one entry per retry.
    worker_resume_delays: list[int] = field(default_factory=lambda: [30, 120, 300])
    max_stages: int = 20
    max_revisions: int = 3
    worker_tools: list[str] = field(default_factory=lambda: ["read", "bash", "edit", "write", "grep", "find", "ls"])
    tool_install_command: list[str] | None = field(default_factory=lambda: ["brew", "install"])
    tool_install_timeout_seconds: int = 900
    # Per-call scratch (the worker's TMPDIR); null means ~/Library/Caches/trypulacion/scratch
    # (paths.cache_root; the former agent-manager cache folder while only it exists).
    scratch_dir: str | None = None
    worktrees_dir: str | None = None
    max_parallel_workers: int = 3
    # Stage 5 Task 3b: the maintenance queue's controller-side defaults. The
    # deadline bounds one maintenance attempt; one automatic transient retry
    # follows a deadline (quota exhaustion is a hold, never a retry); the lock
    # dir holds the per-project maintenance locks (null means
    # <runtime>/maintenance/locks; Task 3c points it at shared project storage).
    maintenance_deadline_seconds: int = 300
    maintenance_transient_retries: int = 1
    maintenance_lock_dir: str | None = None
    # Stage 5 Task 5: the compaction-pressure policy defaults — the fraction
    # of the earlier known host context capacity or native auto-compaction
    # budget at which a phase boundary recommends a native compaction.
    context_policy: dict = field(default_factory=lambda: {"threshold": 0.80})
    # Stage 5 Task 6a: the Pi worker output filter. "rtk" requires a qualified
    # rtk (>= 1.1.0; unavailable versions run unfiltered with a warning); null (the
    # default) enables it exactly when the installed rtk qualifies AND the
    # extension probe passes (its cached result, or AGENT_MANAGER_RTK_PROBE),
    # so the resolved value is always "rtk" or effectively off.
    worker_output_filter: str | None = None
    # What the user approved once for every job, with `approve --remember`.
    standing_grants: dict = field(default_factory=lambda: {"packages": [], "paths": []})
    # Run as [*notify_command, message] when a job needs the user; null for none.
    notify_command: list[str] | None = None
    # Existing profiles remain legacy until explicitly migrated. New supplied profile enables this.
    integration_mode: str = "legacy"
    integration_sources: dict = field(default_factory=dict)
    memory_dir: str | None = None
    # Stage 5 Task 8a: the independent reviewer backend. "pi" (the
    # default) keeps the version-2 Pi reviewer reports; "ocr" selects the
    # Open Code Review backend (wired by Task 8b; the offline core in
    # reviewers.py exists either way). The ocr_* settings pin the effective
    # reviewer identity: the binary, provider/model/effort passed to every
    # run, the review timeout (OCR's concurrent-task budget, minutes), and
    # the --max-tokens-budget token cap (0 = unlimited; a token cap, never a
    # dollar cap). Optional rule/tools JSON files override OCR's embedded
    # defaults and are pinned by content hash.
    review_backend: str | None = None
    ocr_bin: str = "ocr"
    ocr_provider: str = "z-ai-coding"
    ocr_model: str | None = None
    ocr_effort: str = "high"
    ocr_timeout_minutes: int = 15
    ocr_token_budget: int = 0
    ocr_rule_file: str | None = None
    ocr_tools_file: str | None = None
    # Optional Graphify graph context (stage 2). None or absent means disabled;
    # The strict shape is validated without loading the optional plugin.
    graphify: dict | None = None
    # Item 8b: the roles section — manager, worker and reviewer, each with a
    # runtime. None or absent keeps the pre-8b setup built from the old keys
    # above; a roles key wins per key. Validated by check_roles_section and
    # the merged whole in check_effective_roles.
    roles: dict | None = None
    plugins: dict | None = None

    #: Where load() read the profile from, and which keys the file actually
    #: set — plain class attributes (never dataclass fields), so `config
    #: show` can name the source of every effective value. A directly
    #: constructed Config knows neither.
    config_path = ""
    config_keys = ()

    @classmethod
    def load(cls, path: Path):
        document = {}
        if path.exists():
            try:
                document = json.loads(path.read_text())
                cfg = cls(**document)
            except TypeError as exc:
                raise ValueError(f"Unsupported configuration keys in {path}: {exc}") from exc
        else:
            cfg = cls()
        cfg.config_path, cfg.config_keys = str(path), tuple(sorted(document))
        from .plugins import check_plugins
        check_plugins(cfg.plugins if cfg.plugins is not None else {})
        for name, settings in (cfg.plugins or {}).items():
            if "source" in settings:
                cfg.integration_sources = {**cfg.integration_sources, name: settings["source"]}
            if name == "graphify":
                cfg.graphify = {**(cfg.graphify or {}), **settings}
            if name == "ocr":
                for key, value in settings.items():
                    if key != "enabled":
                        setattr(cfg, "ocr_" + key, value)
        if cfg.profile != "manager":
            raise ValueError(f"Profile {cfg.profile!r} is no longer supported; use the unified manager/ profile")
        if cfg.integration_mode not in ("legacy", "superpowers"):
            raise ValueError("integration_mode must be legacy or superpowers")
        if (not isinstance(cfg.integration_sources, dict) or
                any(key not in ("ecc", "superpowers", "ponytail", "pi_memory") or
                    not isinstance(value, str) or not Path(value).expanduser().is_absolute()
                    for key, value in cfg.integration_sources.items())):
            raise ValueError("integration_sources must map admitted packages to absolute paths")
        if cfg.memory_dir is not None and (not isinstance(cfg.memory_dir, str) or
                                           not Path(cfg.memory_dir).expanduser().is_absolute()):
            raise ValueError("memory_dir must be an absolute path or null")
        if cfg.worktrees_dir is not None and (not isinstance(cfg.worktrees_dir, str) or
                                              not Path(cfg.worktrees_dir).expanduser().is_absolute()):
            raise ValueError("worktrees_dir must be an absolute path or null")
        if type(cfg.max_parallel_workers) is not int or cfg.max_parallel_workers < 1:
            raise ValueError("max_parallel_workers must be a positive integer")
        if cfg.maintenance_lock_dir is not None and (
                not isinstance(cfg.maintenance_lock_dir, str)
                or not Path(cfg.maintenance_lock_dir).expanduser().is_absolute()):
            raise ValueError("maintenance_lock_dir must be an absolute path or null")
        # Strict, like every optional section: omitted keeps the default; a
        # present-but-invalid threshold is a configuration error, never a
        # silent fallback.
        policy = cfg.context_policy
        if (not isinstance(policy, dict) or set(policy) != {"threshold"}
                or isinstance(policy["threshold"], bool)
                or not isinstance(policy["threshold"], (int, float))
                or not 0 < policy["threshold"] <= 1):
            raise ValueError('context_policy must be {"threshold": FRACTION} '
                             'with 0 < threshold <= 1')
        if type(cfg.maintenance_transient_retries) is not int or cfg.maintenance_transient_retries < 0:
            raise ValueError("maintenance_transient_retries must be zero or more")
        if cfg.worker_output_filter not in (None, "rtk"):
            raise ValueError('worker_output_filter must be "rtk" or null (null enables the '
                             'filter exactly when the installed rtk qualifies)')
        # Stage 5 Task 8a: the reviewer backend and OCR identity, validated as
        # strictly as every other optional section.
        if (cfg.review_backend not in (None, "pi", "ocr") or
                ("review_backend" in document and cfg.review_backend is None)):
            raise ValueError('review_backend must be "pi" or "ocr"')
        if not BINARY_RE.fullmatch(cfg.ocr_bin):
            raise ValueError("ocr_bin must be a plain executable name")
        for name in ("ocr_provider", "ocr_model"):
            value = getattr(cfg, name)
            if name == "ocr_model" and value is None and name not in document and "model" not in (cfg.plugins or {}).get("ocr", {}):
                continue
            if not isinstance(value, str) or not value.strip() or any(
                    ch.isspace() or ch in "\"'" for ch in value):
                raise ValueError(f"{name} must be a plain non-empty identifier")
        if cfg.ocr_effort not in OCR_EFFORTS:
            raise ValueError("ocr_effort must be one of "
                             + ", ".join(OCR_EFFORTS) + " (OCR's presets)")
        if type(cfg.ocr_timeout_minutes) is not int or cfg.ocr_timeout_minutes <= 0:
            raise ValueError("ocr_timeout_minutes must be a positive number of minutes")
        if type(cfg.ocr_token_budget) is not int or cfg.ocr_token_budget < 0:
            raise ValueError("ocr_token_budget must be zero (unlimited) or a positive token cap")
        # Optional and strict: omitted or {"enabled": false} stays disabled;
        # anything malformed is a configuration error, never a silent default.
        from .graph_config import parse_graphify
        parse_graphify(cfg.graphify)
        # The optional jcode runtime is configured just as strictly (B2); Pi
        # stays the default worker runtime either way.
        if (cfg.worker_runtime not in (None, "pi", "jcode") or
                ("worker_runtime" in document and cfg.worker_runtime is None)):
            raise ValueError('worker_runtime must be "pi" or "jcode"; Pi is the default')
        from .jcode import parse_jcode
        parse_jcode(cfg.jcode)
        ZoneInfo(cfg.timezone)
        if "supervisor" in document:
            check_supervisor(cfg.supervisor, "supervisor")
        if cfg.failover is not None:
            check_supervisor(cfg.failover, "failover")
            # Failover exists for a drained account; the same account cannot help.
            if cfg.failover["provider"] == cfg.supervisor["provider"]:
                raise ValueError("failover must use the other provider than supervisor")
        # Item 8b: the roles section and the merged whole. The worker is the
        # user's choice like a supervisor — any model id and effort the account
        # accepts (the fixed-worker check went); validation lives in
        # check_effective_roles, which the resolver runs on the merged values.
        if cfg.roles is not None:
            check_roles_section(cfg.roles)
        # Every wake greets the worker itself; no other account can report its
        # window. The greeting follows the effective worker (item 8b), so the
        # wake_probe_* keys must point at its account and the Pi identity on it.
        if (cfg.worker_runtime is not None or cfg.supervisor["provider"] is not None
                or cfg.worker_model is not None or cfg.worker_effort is not None or cfg.roles is not None
                or cfg.review_backend is not None or cfg.failover is not None
                or "worker_provider" in document or "wake_probe_provider" in document or "wake_probe_model" in document):
            greeting = wake_greeting(cfg)
            if ("wake_probe_provider" in document or "wake_probe_model" in document) and (cfg.wake_probe_provider, cfg.wake_probe_model) != (
                    greeting["provider"], greeting["model"]):
                raise ValueError("The wake greeting must target the effective primary worker "
                                 f"({greeting['provider']}/{greeting['model']}); set "
                                 "wake_probe_provider and wake_probe_model to match it")
        if cfg.wake_probe_effort is not None and cfg.wake_probe_effort not in EFFORTS:
            raise ValueError("Wake greeting effort must be a supported thinking level")
        if (cfg.claude_metadata_probe_model, cfg.claude_metadata_probe_effort) not in (
            (None, None), ("claude-haiku-4-5-20251001", "low")
        ):
            raise ValueError("Claude metadata probe must use Claude Haiku 4.5 at low effort")
        if not cfg.worker_tools or any(tool not in WORKER_TOOLS for tool in cfg.worker_tools):
            raise ValueError(f"worker_tools must be a non-empty subset of {WORKER_TOOLS}")
        for name in ("tool_install_command", "notify_command"):
            command = getattr(cfg, name)
            if command is not None and (not command or any(not isinstance(a, str) or not a for a in command)):
                raise ValueError(f"{name} must be null or a non-empty list of arguments")
        grants = cfg.standing_grants
        if (not isinstance(grants, dict) or set(grants) != {"packages", "paths"}
                or any(not isinstance(v, list) or any(not isinstance(i, str) for i in v) for v in grants.values())):
            raise ValueError('standing_grants must be {"packages": [...], "paths": [...]}')
        for name in ("quota_retry_seconds", "claude_retry_seconds", "worker_retry_seconds",
                     "call_timeout_seconds", "check_timeout_seconds", "tool_attention_seconds",
                     "tool_install_timeout_seconds", "max_stages", "max_revisions",
                     "maintenance_deadline_seconds"):
            if getattr(cfg, name) <= 0:
                raise ValueError(f"{name} must be positive")
        refresh = cfg.manager_cache_refresh_seconds
        # No upper bound (review 6a63b776c8ec): a refresh longer than the call
        # deadline is harmless — the wait simply ends with the call — so a
        # shorter call_timeout_seconds must not invalidate the default.
        if refresh is not None and (type(refresh) is not int or refresh < 60):
            raise ValueError("manager_cache_refresh_seconds must be null or whole seconds "
                             "of at least 60")
        if type(cfg.auto_fix_rounds) is not int or not 0 <= cfg.auto_fix_rounds <= 5:
            raise ValueError("auto_fix_rounds must be a whole number from 0 to 5")
        delays = cfg.worker_resume_delays
        if not isinstance(delays, list) or any(type(delay) is not int or delay <= 0 for delay in delays):
            raise ValueError("worker_resume_delays must be a list of positive whole seconds (empty for no retries)")
        for provider in ("codex", "claude", "zai"):
            cfg.reset_timestamp(provider)
        return cfg

    def reset_timestamp(self, provider="codex"):
        stamp = {"codex": self.codex_reset_at, "claude": self.claude_reset_at,
                 "zai": self.zai_reset_at}.get(provider)
        if not stamp:
            return None
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo(self.timezone))
        return value.timestamp()

    def save(self, path: Path):
        document = asdict(self)
        if document["supervisor"]["provider"] is None:
            del document["supervisor"]
        if self.failover is None and "failover" not in self.config_keys:
            document.pop("failover")
        if (self.worker_runtime is None and self.worker_model is None and self.worker_effort is None
                and "worker_provider" not in self.config_keys):
            document.pop("worker_provider")
        if self.ocr_model is None and "ocr_effort" not in self.config_keys:
            document.pop("ocr_effort")
        for name in ("worker_runtime", "worker_model", "worker_effort", "ocr_model", "wake_probe_model"):
            if document[name] is None:
                del document[name]
        if self.wake_probe_model is None and "wake_probe_provider" not in self.config_keys:
            document.pop("wake_probe_provider")
        if self.review_backend is None:
            document.pop("review_backend")
        path.write_text(json.dumps(document, indent=2) + "\n")
