"""The trypulacion command line (`agent-manager` stays as its deprecated alias).

``main`` is the entry point: it parses, loads the profile and constructs the
one Store, WorkerCalls, CLIProviders and Engine, then delegates each surface —
:mod:`agent_harness.interactive` owns the interactive-manager commands and
:mod:`agent_harness.headless` the headless job commands. The legacy top-level
names stay as aliases of the grouped commands and call the same handlers;
there is never a second Store, lock registry, runtime directory or call-ID
allocator.

Profile setup and maintenance stay here, owned by neither surface (they have
no ``interactive``/``headless`` group entry):
    `init` — initialize local state; does not invoke models
    `config` — `config show [--folder DIR]` prints each effective role value and
        the file it came from (default, global path, project path; item 8b)
    `plugins` — list plugins and switch them on or off
    `set-reset` — set exact account reset times; naive times use the profile's timezone
    `doctor` — check dependencies without invoking models
    `docs` — the project's working documents: `docs init` creates .docs/<type>/ with
        its own private Git repository, `docs commit` commits it (also automatic
        when a headless job finishes)
    `cleanup` — remove what the calls left behind: deletes the files the given
        calls' reports declared `intermediate` (restorably, under
        refs/agent-manager/) and those calls' scratch directories; every
        undeclared new file is only listed, for the manager to decide
    `install` — install an executable the user approved, with the fixed installer
    `install-skill` — link skills/trypulacion into the Claude Code and Codex skill dirs
        (a former agent-manager link of this harness is replaced, never duplicated)
    `uninstall-skill` — remove the trypulacion skill links (either name) from the skill dirs
    `install-hooks` — install the trypulacion hook into the Claude Code and Codex user hook files
    `uninstall-hooks` — remove the trypulacion hook (either marker) from the Claude Code and Codex user hook files
    `maintenance` — read-only maintenance queue status (Stage 5 Task 3b)
"""
import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .claude_probe import claude_worker_probe
from .compat import compatibility_report
from .pi_probe import pi_manager_probe
from .config import (Config, WORKER_TOOLS, effective_roles, project_config_path, project_root_of,
                     resolve_roles, supervisor_specs, wake_greeting)
from .contract import REPORT_TEMPLATE_PATH
from .codex_probe import codex_reviewer_probe, codex_worker_probe
from .docs import commit_docs, init_docs
from . import headless, host_context, interactive, paths
from .engine import Engine
from .hook_install import TRUST_NOTE, hook_files, install_hooks, uninstall_hooks, interactive_guard_report
from .jcode_probe import jcode_doctor_report, jcode_sandbox_probe
from .jcode_manager_probe import jcode_manager_probe
from .maintenance import add_group as add_maintenance_group, maintenance_command
from .providers import CLIProviders
from .sandbox import SUPERVISOR_CONFIG_VARS, config_dir_conflict
from .skill import install_skill, skill_targets, uninstall_skill
from .store import Store
from .worker import WorkerCalls, install_tool

# The surface code these names moved to stays reachable through `cli`, where
# existing callers and docstrings import it from.
from .headless import chosen_supervisor
from .interactive import (CACHE_REFRESH_UNSET, NOT_STARTED, STILL_RUNNING,
                          graph_retention_references, worker_command)


def profile_cache_refresh(argv):
    """The loaded profile's manager_cache_refresh_seconds for the parser's
    wait help: the profile directory is resolved first (a tiny pre-parse that
    can never print a usage or exit itself — a malformed argv falls back to
    CACHE_REFRESH_UNSET so the real parser reports the error), the profile
    is loaded from that home's config.json, and ANY load failure falls back
    to CACHE_REFRESH_UNSET — main() reports profile problems itself right
    after parsing, never here."""
    probe = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    probe.add_argument("--home", type=Path, default=None)
    try:
        explicit = probe.parse_known_args(argv)[0].home
    except (argparse.ArgumentError, SystemExit):
        return CACHE_REFRESH_UNSET
    try:
        home = paths.resolve_profile_location(explicit).home
        return Config.load(Path(home).resolve() / "config.json").manager_cache_refresh_seconds
    except Exception:  # any profile problem at all: main() reports it itself
        return CACHE_REFRESH_UNSET


def add_docs_group(sub):
    """The `docs` group: the project's working documents (item 2).

    `init` creates .docs/<type>/ with its own private Git repository; `commit`
    commits it, naming a job id in the message when one is given. Neither
    needs the runtime, so both are dispatched before any Store exists."""
    group = sub.add_parser("docs", help="Working documents in .docs/<type>/ with their own Git repository")
    commands = group.add_subparsers(dest="docs_command", required=True)
    init = commands.add_parser("init", help="Create .docs/ with the six type folders and its own repository")
    init.add_argument("--folder", type=Path, default=Path.cwd(),
                      help="Target folder inside a Git repository (default: current directory)")
    commit = commands.add_parser("commit", help="Commit everything in the project's .docs repository")
    commit.add_argument("--folder", type=Path, default=Path.cwd(),
                        help="Target folder inside a Git repository (default: current directory)")
    commit.add_argument("--job", metavar="ID", help="Job id named in the commit message")
    commit.add_argument("--message", metavar="M", help="Commit message (default: one naming the job id)")


def docs_command(args):
    """The `docs` group handler: init or commit the project's documents."""
    if args.docs_command == "init":
        return init_docs(args.folder)
    return commit_docs(args.folder, job_id=args.job, message=args.message)


def add_config_group(sub):
    """The `config` group (item 8b): read-only, no runtime or Store needed."""
    group = sub.add_parser("config", help="The effective configuration")
    commands = group.add_subparsers(dest="config_command", required=True)
    show = commands.add_parser("show", help="Print each effective role value and the file it came from")
    show.add_argument("--folder", type=Path, default=Path.cwd(),
                      help="Project folder whose .trypulacion/config.json joins the merge "
                           "(default: current directory)")


def config_show_command(args, cfg, home) -> int:
    """`config show`: every effective role value with its source — `default`,
    the global config.json's path or the project config.json's path."""
    root = project_root_of(args.folder)
    roles, sources = resolve_roles(cfg, project_root=root)
    roles["reviewer"].setdefault("fallback", None)
    sources["reviewer"].setdefault("fallback", "default")
    print(json.dumps({
        "global_config": str(home / "config.json"),
        "project_config": str(project_config_path(root)),
        "roles": {role: {key: {"value": entry[key], "source": sources[role][key],
                               **({"label": "CLI default"} if key in ("model", "effort") and entry[key] is None else {})}
                         for key in entry if not (role == "worker" and key == "provider"
                                                  and entry["runtime"] != "pi")}
                  for role, entry in roles.items()}}, indent=2))
    return 0


def cleanup_command(args, workers) -> int:
    """The `cleanup` group handler (item 3): the removal, or its exact preview.

    The JSON stays machine-readable on stdout; the restore hint for the
    pre-cleanup snapshot goes to stderr, where a manager's parsing never
    looks."""
    group = None
    explicit_group = getattr(args, "group", False)
    if explicit_group and len(args.ids) != 1:
        raise ValueError("cleanup --group needs exactly one group id")
    if len(args.ids) == 1:
        ident = args.ids[0]
        try:
            from .folder import Folder
            from .folder import repository_identity
            folder = Folder(Path.cwd())
            key = f"worktree_group:{repository_identity(folder)}:{ident}"
            group = workers.store.meta(key)
        except ValueError:
            pass
        if group and not explicit_group:
            from .loops import FixLoops
            try:
                workers.store.get(ident)
                job_exists = True
            except ValueError:
                job_exists = False
            if (workers.calls / ident / "call.json").exists() or FixLoops(workers).is_loop(ident) or job_exists:
                group = None
    if explicit_group and not group:
        raise ValueError(f"Unknown group {args.ids[0]}")
    result = (workers.cleanup_group(Path.cwd(), args.ids[0], dry_run=args.dry_run) if group else
              workers.cleanup(args.ids, dry_run=args.dry_run))
    print(json.dumps(result, indent=2))
    if result.get("pre_cleanup_ref"):
        print(f"restore any removed file with: git -C {result['repository']} checkout "
              f"{result['pre_cleanup_ref']} -- PATH", file=sys.stderr)
    return 0


def parser(cache_refresh=CACHE_REFRESH_UNSET):
    """The command line. `cache_refresh` is the loaded profile's
    manager_cache_refresh_seconds, when the caller has one, so the
    `worker wait` help names the configured Claude refresh value."""
    p = argparse.ArgumentParser(description="Persistent supervisor/worker orchestration")
    p.add_argument("--home", type=Path, default=None,
                   help="Profile directory containing config.json (default: TRYPULACION_HOME, "
                        "the former AGENT_MANAGER_HOME while it is unset, the checkout's "
                        "manager/, or ~/.config/trypulacion)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Initialize local state; does not invoke models")
    headless.add_commands(sub)
    add_docs_group(sub)
    add_config_group(sub)
    plugins = sub.add_parser("plugins", help="List and switch plugins")
    plugin_commands = plugins.add_subparsers(dest="plugin_command", required=True)
    listing = plugin_commands.add_parser("list")
    listing.add_argument("--project", action="store_true")
    for action in ("enable", "disable"):
        item = plugin_commands.add_parser(action)
        item.add_argument("name")
        item.add_argument("--project", action="store_true")
    # Item 3: removing the intermediate products the calls declared. Top
    # level, next to `docs`, because its ids span all three units that own
    # scratch and reports: worker calls, fix loops and headless jobs.
    cleanup = sub.add_parser("cleanup", help="Remove the intermediate files calls declared, and their scratch")
    cleanup.add_argument("ids", nargs="+", metavar="ID",
                         help="Worker call, fix-loop or headless job ids, all belonging to one folder")
    cleanup.add_argument("--dry-run", action="store_true",
                         help="Print exactly what would be removed, change nothing")
    cleanup.add_argument("--group", action="store_true", help="Treat the ID as a worktree group")
    reset = sub.add_parser("set-reset", help="Set exact account reset times; naive times use the profile's timezone",
                           description="Set exact account reset times; naive times use the profile's timezone.")
    reset.add_argument("--codex")
    reset.add_argument("--claude")
    reset.add_argument("--worker", help="Primary GLM-5.3 (Z.ai) reset time")
    doctor = sub.add_parser("doctor", help="Check dependencies without invoking models")
    doctor.add_argument("--quota", action="store_true", help="Also read account quota metadata")
    doctor.add_argument("--sandbox", action="store_true",
                        help="Also prove the worker write boundary (no model call); with jcode selected, "
                             "also run the offline localhost-only jcode probe")
    doctor.add_argument("--runtime", choices=("codex", "claude", "pi", "jcode"), metavar="RUNTIME",
                        help="With --sandbox, also run this worker runtime's boundary probe "
                             "(codex/claude: the offline worker probe, whatever the profile selected)")
    doctor.add_argument("--live", action="store_true", help="With --sandbox, also run one cheap sandboxed GLM-5.3 call")
    install = sub.add_parser("install", help="Install an executable the user approved, with the fixed installer")
    install.add_argument("--binary", required=True)
    install.add_argument("--package", help="Package name, when it differs from the binary")
    for name, help_text in (("install-skill", "Link skills/trypulacion into the Claude Code and Codex skill dirs"),
                            ("uninstall-skill", "Remove the trypulacion skill links from the skill dirs")):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--claude", action="store_true", help="Target ~/.claude/skills (default: both)")
        cmd.add_argument("--codex", action="store_true", help="Target ~/.agents/skills (default: both)")
        cmd.add_argument("--pi", action="store_true", help="Target Pi's user skills")
        cmd.add_argument("--jcode", action="store_true", help="Target jcode's user skills")
        cmd.add_argument("--dry-run", action="store_true", help="Report what would change, change nothing")
        cmd.add_argument("--scope", choices=("global",), help="Explicit opt-in to global skill visibility")
    for name, help_text in (("install-hooks", "Install the trypulacion hook into the Claude Code and Codex user hook files"),
                            ("uninstall-hooks", "Remove the trypulacion hook from the Claude Code and Codex user hook files")):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--claude", action="store_true", help="Target ~/.claude/settings.json (default: both)")
        cmd.add_argument("--codex", action="store_true", help="Target ~/.codex/hooks.json (default: both)")
        cmd.add_argument("--pi", action="store_true", help="Target Pi's user extension")
        cmd.add_argument("--jcode", action="store_true", help="Target jcode's pre-tool hook")
        cmd.add_argument("--dry-run", action="store_true", help="Report what would change, change nothing")
    interactive.add_commands(sub, cache_refresh)
    interactive.add_group(sub, cache_refresh)
    headless.add_group(sub)
    add_maintenance_group(sub)
    return p


def supervisor_config_report(cfg):
    """A8: doctor's findings for CODEX_HOME/CLAUDE_CONFIG_DIR. Both supervisor
    providers are listed; a value resolving inside a host-private folder —
    unreadable inside every sandbox since A1 — explains the conflict plainly.
    `blocked` names the providers this profile can actually launch (the
    configured supervisor and failover); a blocked one fails doctor."""
    in_use = {spec["provider"] for spec in supervisor_specs(cfg, project_root=project_root_of(Path.cwd())) if spec}
    report, blocked = {}, []
    for provider, variable in sorted(SUPERVISOR_CONFIG_VARS.items()):
        entry = {"provider": provider, "set": bool(os.environ.get(variable))}
        conflict = config_dir_conflict(provider, dict(os.environ))
        if conflict:
            _, config, private = conflict
            entry.update(blocked=True, path=str(config), private=str(private),
                         detail=f"{variable} resolves inside {private}, which every sandbox "
                                f"makes unreadable (AM-012); a sandboxed {provider} supervisor "
                                f"cannot read its configuration there, so its launch is refused. "
                                f"Start the harness from a session without {variable}, or point "
                                f"{variable} at a readable folder outside it.")
            if provider in in_use:
                blocked.append(provider)
        report[variable] = entry
    return report, blocked


def resolve_command(args):
    """The legacy-equivalent command for an `interactive`/`headless` group argv."""
    if args.command == "interactive":
        return interactive.resolve(args)
    if args.command == "headless":
        return headless.resolve(args)
    return args.command


def main(argv=None):
    args = parser(cache_refresh=profile_cache_refresh(argv)).parse_args(argv)
    profile = paths.resolve_profile_location(args.home)
    home = profile.home.resolve()
    state = paths.state_root(home)
    doctor_reported = False
    try:
        command = resolve_command(args)
        if not (home / "config.json").exists():
            # Item 7b: the user-home default is created by `init` — nothing
            # else ever writes a profile; every other source (an explicit
            # --home, TRYPULACION_HOME, the checkout's manager/) is a
            # supplied profile that must already exist.
            if profile.source == "user" and command == "init":
                home.mkdir(parents=True, exist_ok=True)
                Config().save(home / "config.json")
            else:
                message = f"Missing {home / 'config.json'}; use a supplied profile directory"
                if profile.source == "user":
                    message += " or run init to create it"
                raise ValueError(message)
        cfg = Config.load(home / "config.json")
        # Read-only graph commands are dispatched before any runtime or Store
        # construction: `graph query` and `graph status` must never create or
        # open the runtime/SQLite store, even on a fresh profile.
        if command == "graph" and args.graph_command in ("query", "status"):
            raise SystemExit(interactive.graph_readonly_command(args, cfg, home))
        if command in ("install-hooks", "uninstall-hooks"):
            # Routed before any runtime or Store construction, like the
            # read-only graph commands: a dry run, a refusal or a job guard
            # must not create runtime data. The target home is the user's
            # HOME (hook_files), not the --home profile, which stays a
            # read-only Config.load here.
            both = not any((args.claude, args.codex, args.pi, args.jcode))
            files = hook_files(claude=both or args.claude, codex=both or args.codex,
                               pi=args.pi, jcode=args.jcode)
            action = install_hooks if args.command == "install-hooks" else uninstall_hooks
            print(json.dumps(action(files, dry_run=args.dry_run), indent=2))
            if args.command == "install-hooks":
                print(TRUST_NOTE)
            return
        if command == "docs":
            # Routed before any runtime or Store construction, like the hook
            # commands: `docs init` must not create runtime data in the
            # project's --home profile, and a refusal must change nothing.
            print(json.dumps(docs_command(args), indent=2))
            return
        if command == "config":
            # Item 8b: read-only like `docs` — a refused project file must not
            # create runtime data either.
            raise SystemExit(config_show_command(args, cfg, home) or 0)
        if command == "plugins":
            from .plugins import REGISTRY, installed, resolve_plugins
            root = project_root_of(Path.cwd())
            effective = resolve_plugins(cfg, root if args.project else None)
            if args.plugin_command == "list":
                print(json.dumps({name: {**settings, "installed": None if name == "graphify" and not settings["enabled"]
                                         else installed(name, settings, cfg)}
                                  for name, settings in effective.items()}, indent=2))
                return
            if args.name not in REGISTRY:
                raise ValueError(f"Unknown plugin: {args.name}")
            path = project_config_path(root) if args.project else home / "config.json"
            document = json.loads(path.read_text()) if path.exists() else {}
            document.setdefault("plugins", {}).setdefault(args.name, {})["enabled"] = args.plugin_command == "enable"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(document, indent=2) + "\n")
            print(json.dumps({"plugin": args.name, "enabled": args.plugin_command == "enable", "path": str(path)}))
            return
        store = Store(state)
        store.cfg = cfg
        # Task 2b: the host prompt spool joins the enrolled sessions' events
        # idempotently on the next harness command (this one), before any
        # command runs. Capture trouble never fails the command: it becomes
        # a visible non-context event instead.
        try:
            host_context.ingest_spool(store)
        except Exception as exc:
            try:
                store.event("context_capture_failed", stage="spool_ingest", error=str(exc))
            except Exception:
                pass
        # Task 4: recover the state file a crash left stale, then say so when
        # the host compacted and the harness has not re-read its authoritative
        # state since (stderr: command stdout stays machine-parseable). Like
        # the spool ingest this never fails the command.
        try:
            from . import restore
            restore.ensure_current(store)
            if host_context.compaction_pending(store):
                print(host_context.COMPACTION_NOTICE, file=sys.stderr)
        except Exception as exc:
            try:
                store.event("context_capture_failed", stage="state_refresh", error=str(exc))
            except Exception:
                pass
        # Task 3b: the maintenance group is read-only queue status — no
        # locks, no launches, nothing created — except Task 7a's `run`, which
        # drives queued graph refreshes through the queue's own bounded path.
        if command == "maintenance":
            print(maintenance_command(args, store, cfg))
            return
        workers = WorkerCalls(cfg, store, home)
        if command == "cleanup":
            raise SystemExit(cleanup_command(args, workers) or 0)
        # The interactive surface dispatches over the same Store/WorkerCalls
        # pair as the legacy `worker`, `usage`, `skills` and `graph` names.
        # A None result is the legacy plain return: exit status 0.
        if command in interactive.COMMANDS:
            raise SystemExit(interactive.dispatch(args, cfg, home, store, workers) or 0)
        if command == "install":
            print(json.dumps(install_tool(cfg, store, args.binary, args.package), indent=2))
            return
        if command in headless.RUNNER_COMMANDS:
            raise SystemExit(headless.dispatch_runner(args, home, store) or 0)
        if command in ("install-skill", "uninstall-skill"):
            # Neither flag means both; either flag narrows to what it names.
            both = not any((args.claude, args.codex, args.pi, args.jcode))
            if args.command == "install-skill" and (both or args.codex) and args.scope != "global":
                raise ValueError("Project skill visibility belongs to setup-dev-repo; use --scope global for an explicit global install")
            targets = skill_targets(claude=both or args.claude, codex=both or args.codex,
                                    pi=args.pi, jcode=args.jcode)
            link = install_skill if args.command == "install-skill" else uninstall_skill
            print(json.dumps(link(targets, dry_run=args.dry_run), indent=2))
            return
        # The headless job commands and the remaining setup commands run with
        # the one providers/Engine pair, exactly as before the split.
        if command in headless.COMMANDS or command in ("init", "set-reset", "doctor"):
            providers = CLIProviders(cfg, store)
            engine = Engine(cfg, store, providers, workers)
        if command in headless.COMMANDS:
            raise SystemExit(headless.dispatch(args, cfg, home, store, workers, providers, engine) or 0)
        if command == "init":
            store.event("runtime_initialized", profile=cfg.profile, timezone=cfg.timezone)
            print(f"Initialized {store.root}")
        elif command == "set-reset":
            if not args.codex and not args.claude and not args.worker:
                raise ValueError("Provide --codex, --claude and/or --worker as an ISO date/time")
            worker_provider = effective_roles(cfg, project_root=project_root_of(Path.cwd()))["worker"]["provider"]
            for option, provider in (("codex", "codex"), ("claude", "claude"), ("worker", worker_provider)):
                stamp = getattr(args, option)
                if stamp:
                    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=ZoneInfo(cfg.timezone))
                    if dt.timestamp() <= datetime.now().timestamp():
                        raise ValueError("Reset time must be in the future")
                    store.set_meta(f"manual_reset_{provider}", dt.timestamp())
                    store.event("reset_updated", provider=provider, reset_at=dt.timestamp())
            print("Reset metadata updated. A watching runner reloads it within 60 seconds.")
        elif command == "doctor":
            # Item 8b: doctor reports the effective roles (the resolver's
            # view; identical to the old keys when no roles are set). Run
            # from a project folder, the project's .trypulacion/config.json
            # joins the merge like everywhere else; one resolved set serves
            # the whole report.
            project = project_root_of(Path.cwd())
            roles = effective_roles(cfg, project_root=project)
            greeting = wake_greeting(cfg, project)
            supervisor, failover = supervisor_specs(cfg, roles)
            result = {"python": sys.version.split()[0], "profile": cfg.profile,
                      "profile_location": {"home": str(home), "state": str(state),
                                           "source": profile.source, "why": profile.why},
                      "roles": {"supervisor": supervisor, "failover": failover,
                                "manager": roles["manager"], "reviewer": {"fallback": None, **roles["reviewer"]},
                                "interactive_supervisor": "the agent session using the skill",
                                "worker": [roles["worker"]["model"], roles["worker"]["effort"]],
                                "worker_provider": roles["worker"]["provider"],
                                "worker_runtime": roles["worker"]["runtime"],
                                "worker_fallback": roles["worker"]["fallback"],
                                "wake_probe": [greeting["provider"], greeting["model"],
                                               greeting["effort"]]},
                      "worker_tools": {"allowed": WORKER_TOOLS, "default": cfg.worker_tools},
                      "worker_report_template": {"path": str(REPORT_TEMPLATE_PATH),
                                                 "valid": True, "schema_match": True},
                      "tool_installer": {"command": cfg.tool_install_command,
                                         "resolved": shutil.which(cfg.tool_install_command[0])
                                         if cfg.tool_install_command else None},
                      "standing_grants": cfg.standing_grants,
                      "executables": {name: shutil.which(binary) for name, binary in
                                      (("git", "git"), ("codex", cfg.codex_bin), ("claude", cfg.claude_bin),
                                       ("pi", cfg.pi_bin), ("ocr", cfg.ocr_bin))}}
            result["executables"]["sandbox-exec"] = shutil.which("/usr/bin/sandbox-exec")
            result["compatibility"] = compatibility_report(cfg, roles)
            # Item 7b: the checkout profile is a live one inside a checkout;
            # doctor says how to move it into the user's home, doing nothing
            # automatically (the copy is the user's decision).
            if profile.source == "checkout":
                result["profile_location"]["migration"] = (
                    f"checkout profile in use; copy config.json to {paths.user_profile_root()} "
                    "to move it into your home (nothing is moved automatically)")
            # Publish 3: the former agent-manager folders are honoured while only
            # they exist; doctor says so in one line, doing nothing automatically.
            elif profile.migration:
                result["profile_location"]["migration"] = profile.migration
            if args.quota:
                for provider in ("codex", "claude"):
                    try:
                        result[f"{provider}_quota"] = providers.quota(provider)
                    except Exception as exc:
                        result[f"{provider}_quota_error"] = str(exc)
            if args.sandbox:
                result["sandbox"] = workers.self_test(live=args.live)
                # Probe jcode when a worker or reviewer can use it.
                if (roles["worker"]["runtime"] == "jcode"
                        or (roles["worker"].get("fallback") or {}).get("runtime") == "jcode"
                        or roles["reviewer"]["runtime"] == "jcode"
                        or (roles["reviewer"].get("fallback") or {}).get("runtime") == "jcode"):
                    result["sandbox"]["jcode"] = jcode_sandbox_probe(cfg, store.root / "doctor")
                # Item 4a-2: the offline Codex worker boundary probe, stored
                # with the CLI version — the gate `worker start --runtime
                # codex` reads. It runs when the codex runtime is the
                # effective worker, its configured fallback, or --runtime
                # codex names it explicitly (the command the start refusal
                # gives on a Pi-only profile); a Pi-only profile never pays
                # for it otherwise.
                codex_worker = (roles["worker"]["runtime"] == "codex"
                                or (roles["worker"].get("fallback") or {}).get("runtime") == "codex"
                                or args.runtime == "codex")
                if codex_worker:
                    result["sandbox"]["codex_worker"] = codex_worker_probe(
                        cfg, store, store.root / "doctor")
                if (codex_worker or roles["reviewer"]["runtime"] == "codex"
                        or (roles["reviewer"].get("fallback") or {}).get("runtime") == "codex"):
                    result["sandbox"]["codex_reviewer"] = codex_reviewer_probe(
                        cfg, store, store.root / "doctor")
                # Item 8c-1: the offline Claude worker boundary probe, stored
                # with the CLI version the same way — the gate `worker start
                # --runtime claude` reads. It runs when the claude runtime is
                # the effective worker, its configured fallback, or
                # --runtime claude names it explicitly (the command the start
                # refusal gives on a Pi-only profile); a Pi-only profile
                # never pays for it otherwise.
                claude_worker = (roles["worker"]["runtime"] == "claude"
                                 or (roles["worker"].get("fallback") or {}).get("runtime") == "claude"
                                 or roles["reviewer"]["runtime"] == "claude"
                                 or (roles["reviewer"].get("fallback") or {}).get("runtime") == "claude"
                                 or args.runtime == "claude")
                if claude_worker:
                    result["sandbox"]["claude_worker"] = claude_worker_probe(
                        cfg, store, store.root / "doctor")
                if (args.runtime == "pi" or roles["manager"]["runtime"] == "pi"
                        or (roles["manager"].get("fallback") or {}).get("runtime") == "pi"):
                    result["sandbox"]["pi_manager"] = pi_manager_probe(cfg, store, store.root / "doctor")
                if (args.runtime == "jcode" or roles["manager"]["runtime"] == "jcode"
                        or (roles["manager"].get("fallback") or {}).get("runtime") == "jcode"):
                    result["sandbox"]["jcode_manager"] = jcode_manager_probe(cfg, store, store.root / "doctor")
            # Metadata only: the configured jcode key file is stat'ed, never
            # read, and its contents never reach the report.
            result["interactive_hosts"] = interactive_guard_report()
            result["jcode"] = jcode_doctor_report(cfg, roles)
            result["executables"]["jcode"] = result["jcode"]["resolved"]
            from .plugins import installed, resolve_plugins
            plugin_settings = resolve_plugins(cfg, project)
            result["plugins"] = {name: ("off" if not settings["enabled"] else
                                        "on" if installed(name, settings, cfg) else "missing")
                                 for name, settings in plugin_settings.items()}
            config_report, config_blocked = supervisor_config_report(cfg)
            result["supervisor_config"] = config_report
            store.event("doctor_completed", result=result)
            print(json.dumps(result, indent=2))
            doctor_reported = True
            required = {"git", "sandbox-exec"}
            for role in roles.values():
                required.add(role["runtime"])
                if role.get("fallback"):
                    required.add(role["fallback"]["runtime"])
            if args.sandbox and args.runtime:
                required.add(args.runtime)
            missing = sorted(name for name in required if not result["executables"][name])
            if result["jcode"]["selected"] and not result["jcode"]["ready"]:
                raise ValueError("The selected jcode worker runtime is not usable: "
                                 + "; ".join(result["jcode"]["problems"])
                                 + " — " + result["jcode"]["next"]
                                 + ("; missing required executables: " + ", ".join(missing) if missing else ""))
            if missing:
                raise ValueError("Missing required executables: " + ", ".join(missing))
            if args.sandbox and not result["sandbox"]["ok"]:
                raise ValueError("The worker write boundary did not hold; see the sandbox evidence above")
            if args.sandbox and not result["sandbox"].get("jcode", {"ok": True})["ok"]:
                raise ValueError("The offline jcode sandbox probe failed; see sandbox.jcode above")
            if args.sandbox and not result["sandbox"].get("codex_worker", {"ok": True})["ok"]:
                raise ValueError("The offline Codex worker boundary probe failed; see "
                                 "sandbox.codex_worker above")
            if args.sandbox and not result["sandbox"].get("codex_reviewer", {"ok": True})["ok"]:
                raise ValueError("The offline Codex reviewer boundary probe failed; see "
                                 "sandbox.codex_reviewer above")
            if args.sandbox and not result["sandbox"].get("claude_worker", {"ok": True})["ok"]:
                raise ValueError("The offline Claude worker boundary probe failed; see "
                                 "sandbox.claude_worker above")
            if args.sandbox and not result["sandbox"].get("pi_manager", {"ok": True})["ok"]:
                raise ValueError("The offline Pi manager boundary probe failed; see sandbox.pi_manager above")
            if args.sandbox and not result["sandbox"].get("jcode_manager", {"ok": True})["ok"]:
                raise ValueError("The offline jcode manager boundary probe failed; see sandbox.jcode_manager above")
            if config_blocked:
                raise ValueError("Supervisor configuration is unreadable inside the sandbox for: "
                                 + ", ".join(config_blocked) + "; see supervisor_config above")
            print("PASS: checks passed; login not verified", file=sys.stderr)
    except KeyboardInterrupt:
        print("Stopped. Durable job state is available for the next run.", file=sys.stderr)
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError) as exc:
        if doctor_reported:
            print(f"FAIL: {exc}; login not verified", file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
