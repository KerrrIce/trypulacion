"""The interactive-manager interface: parsing and dispatch only.

This module owns the commands an interactive manager session runs directly.
``trypulacion interactive <command>`` and the legacy top-level names below
parse through the same builders and dispatch through the same handler
functions; the one Store, lock registry and runtime are constructed by
:func:`agent_harness.cli.main`, never here. The ``worker`` call commands are
hoisted one level into the ``interactive`` group, so ``interactive start``
is exactly ``worker start``.

Top-level commands this surface owns (also reachable as
``trypulacion interactive <command>``):
    `worker` — run one stage on the sandboxed GLM-5.3 worker, in a folder,
        in place (start, wait, show, diff, review, resume, stop, list,
        schema, prune and the internal `_run`/`_loop` drivers, hoisted)
    `usage` — show whether the worker account is usable (shared with headless)
    `skills` — inspect role-eligible expertise without activating it
    `graph` — graph context: availability, preparation and bounded queries

Group-only commands (Stage 5 Task 2a; no legacy top-level alias, per the
spec — they belong to the interactive surface alone):
    `interactive session start` — enroll the current host session as a durable
        context session (idempotent per host session identity) and print it
    `interactive session status` — the enrolled session, its event counts,
        the last import cursor/completeness, the prompt-spool state, the
        per-host compaction re-injection capability, and (Task 5) the
        `context pressure:` line with the current policy decision (stderr;
        the JSON carries it as `context_pressure`)
    `interactive events` — replay the session's controller context events
        after a seq (`--after N [--limit M]`), or `interactive events import
        --host codex|claude|pi|jcode --source PATH` to import the visible host
        messages of one transcript into the current session (Task 2b)
    `interactive state` — build, print and persist the authoritative state
        snapshot for the enrolled session (the post-compaction manual
        restore; `--json` prints the record) and refresh the hook's state
        file (Stage 5 Task 4)
    `interactive accept` — record one accepted stage (Task 7a): the
        acceptance event plus the queued Graphify refresh of the accepted
        snapshot; `--review CALL` (Task 8b) ties the acceptance to that
        review's reviewed tree and records an OCR review's specification
        acceptance
"""
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

from .config import MANAGER_CACHE_REFRESH_SECONDS, WORKER_TOOLS, effective_roles, project_root_of
from .contract import role_report_schema
from .context import ContextStore, derive_identity
from . import context_policy
from . import host_context, paths
from .folder import Folder, repository_identity, run_git
from .graph_bridge import (GraphStore, graph_known_bindings, graph_known_artifacts,
                           graph_retention_references)
from .graph_config import parse_graphify
from .integrations import Integrations, ROLES, body
from .loops import FixLoops
from .worker import ACTIVE, effective_checks, plan_waves

# Exit codes a calling agent can branch on.
NOT_STARTED, STILL_RUNNING = 3, 2

# The commands this surface owns; `main` routes these here once the one
# Store/WorkerCalls pair exists. `usage` is shared with the headless surface.
# `session`, `events` (Task 2a) and `state` (Task 4) exist only inside the
# `interactive` group.
COMMANDS = ("worker", "usage", "skills", "graph", "session", "events", "state",
           "accept")

# The `worker` call commands, hoisted one level into the `interactive` group;
# keep in step with _add_call_commands.
WORKER_CALL_COMMANDS = frozenset({
    "start", "review", "wait", "show", "diff", "stop", "resume",
    "schema", "list", "prune", "plan-check", "integrate", "deliver", "group", "_run", "_loop",
})

WORKER_HELP = "Run one stage on the sandboxed GLM-5.3 worker, in a folder, in place"
USAGE_HELP = "Show whether the worker account is usable"
SKILLS_HELP = "Inspect role-eligible expertise without activating it"
GRAPH_HELP = "Graph context: availability, preparation and bounded queries"
SESSION_HELP = "The durable interactive context session (Task 2a): enroll and inspect it"
EVENTS_HELP = ("Replay the enrolled session's controller context events after a seq, or "
               "`events import` the visible host messages of one transcript (Task 2b)")
STATE_HELP = ("Print and persist the authoritative state snapshot — the post-compaction "
              "manual restore (Task 4); `--json` prints the record")
ACCEPT_HELP = ("Record one accepted stage (Task 7a): the acceptance event plus the queued "
               "Graphify refresh of the accepted snapshot")
GROUP_HELP = ("Interactive manager surface: the worker, usage, skills, graph, session "
              "and events commands (aliases of the top-level names, except the "
              "group-only session/events/accept commands)")

#: The wait help's `cache_refresh` values: CACHE_REFRESH_UNSET means "no
#: loaded profile value given" (render the default); None means the profile
#: key manager_cache_refresh_seconds is null (the refresh is off — render the
#: plain 7200 s wait); an int is that profile's configured value.
CACHE_REFRESH_UNSET = object()


def wait_timeout_help(cache_refresh=CACHE_REFRESH_UNSET):
    """The `worker wait --timeout` help: a Claude Code manager waits with the
    profile's manager_cache_refresh_seconds (the loaded profile's value when
    the caller has one, else the default) so its one background wait ends
    before the prompt cache expires; Codex hosts keep the plain 7200 s wait."""
    if cache_refresh is CACHE_REFRESH_UNSET:
        seconds = MANAGER_CACHE_REFRESH_SECONDS
    elif cache_refresh is None:
        seconds = 7200
    else:
        seconds = cache_refresh
    return ("Seconds (default 90: under the 2-minute shell limit of agent hosts). "
            "A Claude Code manager waits with the profile's "
            f"manager_cache_refresh_seconds ({seconds}; 7200 when null) so the wait "
            "ends before its prompt cache expires; a Codex host waits with 7200")


def _add_call_commands(calls, cache_refresh=CACHE_REFRESH_UNSET):
    """The worker call subcommands, added to one subparsers action."""
    start = calls.add_parser("start", help="Snapshot the folder and launch a detached worker call")
    start.add_argument("--folder", type=Path, default=Path.cwd(), help="Folder to work in (default: current directory)")
    start.add_argument("--stage", required=True,
                       help='Stage JSON file, or - for stdin: {"title","task","acceptance","context"?}')
    start.add_argument("--group", help="Worktree group identifier")
    start.add_argument("--task", help="Task identifier within the group")
    plan = calls.add_parser("plan-check", help="Schedule stage files into non-overlapping waves")
    plan.add_argument("files", nargs="+", type=Path)
    plan.add_argument("--done", default="", help="Comma-separated completed stage IDs")
    start.add_argument("--mode", choices=("legacy", "superpowers"), help="Default: profile integration_mode")
    start.add_argument("--runtime", choices=("pi", "jcode", "codex", "claude"),
                       help="Worker runtime for this call (default: profile worker_runtime, pi)")
    start.add_argument("--tools", help=f"Comma-separated worker tools from {','.join(WORKER_TOOLS)} "
                                       "(default: the stage preset's tools, else the profile's)")
    start.add_argument("--requires", action="append", default=[], metavar="BINARY[:PACKAGE]",
                       help="An executable the stage needs; the call is refused while it is missing")
    start.add_argument("--cwd", help="Working directory inside the folder or a writable path")
    start.add_argument("--grant", action="append", default=[], metavar="PATH",
                       help="Extra writable path; pass only what the user approved")
    start.add_argument("--review-spec", type=Path, metavar="SPEC",
                       help="Approved specification: failed checks and blocking review findings go back to "
                            "the same worker up to --fix-rounds times (a fix loop; needs superpowers mode)")
    start.add_argument("--fix-rounds", type=int, metavar="N",
                       help="Automatic fix rounds before you are needed again, 0-5 "
                            "(default: the profile's auto_fix_rounds)")
    start.add_argument("--no-task-review", action="store_true", help="Skip the grouped task review")
    wait = calls.add_parser("wait", help="Block until a call finishes or the timeout passes")
    wait.add_argument("call_id")
    wait.add_argument("call_ids", nargs="*")
    wait.add_argument("--timeout", type=float, default=90,
                      help=wait_timeout_help(cache_refresh))
    wait.add_argument("--show", action="store_true",
                      help="Print the call's digest instead of JSON once it has ended")
    show = calls.add_parser("show", help="Report, changed files, failure and optional diff/trace of a call")
    show.add_argument("call_id")
    show.add_argument("--diff", action="store_true", help="Include the full diff between the snapshots")
    show.add_argument("--trace", type=int, default=0, metavar="N", help="Include the last N worker tool calls")
    show.add_argument("--json", action="store_true", help="Print the raw status as JSON")
    since = calls.add_parser("diff", help="What changed in the folder since a call ended (your own edits included)")
    since.add_argument("call_id")
    since.add_argument("--stat", action="store_true", help="Changed files only")
    stop = calls.add_parser("stop", help="Stop a running call; its partial work is snapshotted")
    stop.add_argument("call_id")
    resume = calls.add_parser("resume", help="Continue an ended call's conversation in a new call "
                                             "(after a stop, a failure, or with revision feedback)")
    resume.add_argument("call_id")
    resume.add_argument("--skills", help="Replacement comma-separated admitted skill IDs; empty clears selections")
    resume.add_argument("--tools", help="Replacement comma-separated task tools")
    resume.add_argument("--runtime", choices=("pi", "jcode", "codex", "claude"),
                        help="Must match the original call's runtime; conversations are not portable")
    note = resume.add_mutually_exclusive_group()
    note.add_argument("--note", default="", help="The manager's next message to the worker")
    note.add_argument("--note-file", metavar="FILE", help="Read the note from a file, or - for stdin")
    listing = calls.add_parser("list", help="List worker calls in this repository, newest first")
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument("--folder", type=Path, help="List the calls of the repository holding DIR (default: current)")
    scope.add_argument("--all", action="store_true", help="List every call, in every folder")
    prune = calls.add_parser("prune", help="Delete old worker snapshot refs under refs/agent-manager/ (the internal ref prefix, unchanged)")
    prune.add_argument("--folder", type=Path, default=Path.cwd(), help="Repository folder (default: current directory)")
    prune.add_argument("--older-than", type=float, default=7, metavar="DAYS",
                       help="Prune calls older than this many days (default: 7)")
    prune.add_argument("--dry-run", action="store_true", help="Report what would be deleted, change nothing")
    runner = calls.add_parser("_run")
    runner.add_argument("call_id")
    loop_driver = calls.add_parser("_loop")
    loop_driver.add_argument("loop_id")
    schema = calls.add_parser("schema", help="Print the required version-2 report schema for a role")
    schema.add_argument("--role", choices=ROLES, default="implement")
    review = calls.add_parser("review", help="Start a fresh read-only review of an ended integrated call")
    review.add_argument("call_id", nargs="?")
    review.add_argument("--group")
    review.add_argument("--spec", type=Path, required=True, help="Approved specification")
    review.add_argument("--final", action="store_true")
    review.add_argument("--base-call", help="First implementation call for a cumulative review")
    review.add_argument("--skills", help="Comma-separated admitted skill IDs; default: original ECC selection")
    review.add_argument("--runtime", choices=("pi", "jcode", "claude", "codex"),
                        help="Reviewer runtime for this call (default: profile worker_runtime)")
    for command in ("integrate", "deliver"):
        operation = calls.add_parser(command, help=f"{command.capitalize()} a worktree group")
        operation.add_argument("group")
        operation.add_argument("--folder", type=Path, default=Path.cwd())
    group = calls.add_parser("group", help="Manage worktree groups")
    group_commands = group.add_subparsers(dest="group_command", required=True)
    abandon = group_commands.add_parser("abandon")
    abandon.add_argument("group")
    abandon.add_argument("--folder", type=Path, default=Path.cwd())


def add_usage(sub):
    """`usage`, shared by `worker`-style and headless-style invocation."""
    usage = sub.add_parser("usage", help=USAGE_HELP)
    usage.add_argument("--refresh", action="store_true", help="Greet the worker (a few tokens) to refresh its state")


def add_skills(sub):
    """`skills`: the role-eligible expertise catalogue, never activated."""
    skills = sub.add_parser("skills", help=SKILLS_HELP)
    skills.add_argument("action", choices=("list", "inspect"))
    skills.add_argument("skill_id", nargs="?")
    skills.add_argument("--folder", type=Path, default=Path.cwd())
    skills.add_argument("--role", choices=("manager", "worker"), default="worker")


def add_graph(sub):
    """`graph`: availability, preparation and bounded queries."""
    graphs = sub.add_parser("graph", help=GRAPH_HELP)
    graph_commands = graphs.add_subparsers(dest="graph_command", required=True,
                                           metavar="{status,prepare,query,prune}")
    graph_status = graph_commands.add_parser("status", help="Availability, scope and known bindings (read-only)")
    graph_status.add_argument("--folder", type=Path, default=Path.cwd(),
                              help="Folder inside a Git repository (default: current directory)")
    graph_prepare = graph_commands.add_parser(
        "prepare", help="Controller operation: capture/prepare the scope's graph and bind it")
    graph_prepare.add_argument("--folder", type=Path, default=Path.cwd(),
                               help="Folder to work in (default: current directory)")
    graph_prepare.add_argument("--scope", metavar="REL", help="Scope path relative to the repository root (default: the folder)")
    graph_query = graph_commands.add_parser("query", help="Pure bounded query through an existing binding")
    graph_query.add_argument("--binding", type=Path, required=True, metavar="FILE",
                             help="Binding document written by `graph prepare`")
    target = graph_query.add_mutually_exclusive_group(required=True)
    target.add_argument("--question", metavar="TEXT", help="Natural-language question")
    target.add_argument("--seed", action="append", default=[], dest="seeds", metavar="SYMBOL",
                        help="Exact node id, label or scope-relative file path (repeatable)")
    graph_query.add_argument("--mode", choices=("bfs", "dfs"), default="bfs")
    graph_query.add_argument("--depth", type=int, default=2)
    graph_query.add_argument("--budget-tokens", type=int, dest="budget_tokens")
    graph_query.add_argument("--max-bytes", type=int, dest="max_bytes")
    graph_prune = graph_commands.add_parser(
        "prune", help="Delete unprotected graphs older than the threshold (retention)")
    graph_prune.add_argument("--dry-run", action="store_true",
                             help="Print the exact deletion plan, change nothing")
    graph_prune.add_argument("--older-than", type=float, default=7.0, metavar="DAYS",
                             help="Delete unprotected graphs older than this many days (default: 7)")


def add_session(sub):
    """`session` (group-only, Task 2a): the durable interactive session."""
    session = sub.add_parser("session", help=SESSION_HELP)
    commands = session.add_subparsers(dest="session_command", required=True,
                                       metavar="{start,status}")
    start = commands.add_parser(
        "start", help="Enroll the current host session as a context session (idempotent); prints it")
    start.add_argument("--host", metavar="NAME",
                       help="Host name (codex, claude, ...); default: derived from the environment")
    start.add_argument("--host-session-id", metavar="ID",
                       help="The host session's id; default: derived from the environment "
                            "(AGENT_MANAGER_SESSION_ID with AGENT_MANAGER_HOST, "
                            "CLAUDE_CODE_SESSION_ID, CODEX_SESSION_ID, CODEX_THREAD_ID)")
    start.add_argument("--folder", type=Path, default=Path.cwd(),
                       help="Folder the session works in (default: current directory)")
    start.add_argument("--job-id", metavar="ID", help="Headless job this session runs, when it runs one")
    commands.add_parser("status", help="The enrolled session and its event counts")


def add_events(sub):
    """`events` (group-only, Task 2a/2b): bounded replay, or host import."""
    events = sub.add_parser("events", help=EVENTS_HELP)
    events.add_argument("--after", type=int, metavar="N",
                        help="Return events with a seq greater than N (the replay form)")
    events.add_argument("--limit", type=int, default=100, metavar="M",
                        help="At most this many events (default 100)")
    events.add_argument("--session-id", metavar="ID",
                        help="Another enrolled session (default: the runtime's current one)")
    commands = events.add_subparsers(dest="events_command", metavar="import")
    importer = commands.add_parser(
        "import", help="Import the visible host messages of one transcript into the "
                       "current session (counts and completeness; idempotent)")
    importer.add_argument("--host", required=True, choices=host_context.SUPPORTED_HOSTS,
                          help="Which host's transcript shape the source follows")
    importer.add_argument("--source", type=Path, required=True, metavar="PATH",
                          help="The transcript to import (never a default under ~)")


def add_state(sub):
    """`state` (group-only, Task 4): the authoritative state snapshot."""
    state = sub.add_parser("state", help=STATE_HELP)
    state.add_argument("--json", action="store_true",
                       help="Print the snapshot record as JSON instead of the block")
    state.add_argument("--folder", type=Path, default=Path.cwd(),
                       help="Folder the session works in (default: current directory)")


def add_accept(sub):
    """`accept` (group-only, Task 7a): record an accepted stage and queue its
    Graphify refresh. Task 8b adds `--review`: tie the acceptance to that
    review's reviewed tree (refused on a mismatch) and, for an OCR review,
    record the specification acceptance only the manager can give."""
    accept = sub.add_parser("accept", help=ACCEPT_HELP)
    accept.add_argument("--stage", required=True, metavar="ID",
                        help="The accepted stage's id (for example job-1:3)")
    accept.add_argument("--commit", metavar="REV", default="HEAD",
                        help="The accepted commit (default: HEAD, resolved to a commit id)")
    accept.add_argument("--review", metavar="CALL",
                        help="Tie the acceptance to that review call's reviewed tree; a "
                             "mismatched tree is refused. For an OCR review this records "
                             "the specification acceptance the review never decided")


def add_commands(sub, cache_refresh=CACHE_REFRESH_UNSET):
    """The legacy top-level commands owned by the interactive surface."""
    worker = sub.add_parser("worker", help=WORKER_HELP)
    calls = worker.add_subparsers(dest="worker_command", required=True,
                                  metavar="{start,review,wait,show,diff,stop,resume,schema,list,prune}")
    _add_call_commands(calls, cache_refresh)
    add_usage(sub)
    add_skills(sub)
    add_graph(sub)


def add_group(sub, cache_refresh=CACHE_REFRESH_UNSET):
    """The `interactive` group: the same builders, the same handlers."""
    group = sub.add_parser("interactive", help=GROUP_HELP)
    inner = group.add_subparsers(dest="interactive_command", required=True)
    _add_call_commands(inner, cache_refresh)
    add_usage(inner)
    add_skills(inner)
    add_graph(inner)
    add_session(inner)
    add_events(inner)
    add_state(inner)
    add_accept(inner)


def resolve(args):
    """The legacy-equivalent interactive-surface command for a parsed argv.

    A hoisted worker call command (``interactive start ...``) resolves to the
    ``worker`` handler and sets the dest that handler reads; everything else
    keeps its own name. A shared command reached through the headless group
    (``headless usage``) resolves here too, because the interactive surface
    owns the one ``usage`` handler.
    """
    if args.command == "headless":
        return args.headless_command
    if args.command != "interactive":
        return args.command
    inner = args.interactive_command
    if inner in WORKER_CALL_COMMANDS:
        args.worker_command = inner
        return "worker"
    return inner


def load_stage(source):
    text = sys.stdin.read() if source == "-" else Path(source).read_text()
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Stage is not valid JSON: {exc}") from exc


def worker_command(args, workers, loops=None):
    """Run a `worker` subcommand; returns the process exit code."""
    loops = loops if loops is not None else FixLoops(workers)
    if args.worker_command == "_run":
        workers.run(args.call_id)
        return 0
    if args.worker_command == "_loop":
        loops.drive(args.loop_id)
        return 0
    if args.worker_command in ("integrate", "deliver", "group"):
        if args.worker_command == "integrate":
            result = workers.integrate(args.folder, args.group)
        elif args.worker_command == "deliver":
            result = workers.deliver(args.folder, args.group)
        else:
            result = workers.abandon_group(args.folder, args.group)
        print(json.dumps(result, indent=2))
        return 0 if result["status"] in ("integrated", "delivered", "abandoned") else NOT_STARTED
    if args.worker_command == "plan-check":
        try:
            stages = []
            for path in args.files:
                stage = load_stage(path)
                if not isinstance(stage, dict):
                    raise ValueError(f"Stage {path} must be a JSON object")
                stages.append({**stage, "id": stage.get("id", path.name.removesuffix(".json"))})
            print(json.dumps(plan_waves(stages, workers.cfg.max_parallel_workers,
                                        {item.strip() for item in args.done.split(",") if item.strip()})))
            return 0
        except (OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}))
            return 2
    if args.worker_command == "start":
        tools = [tool.strip() for tool in args.tools.split(",")] if args.tools else None
        if args.tools == "" and (args.runtime or effective_roles(
                workers.cfg, project_root=project_root_of(args.folder))["worker"]["runtime"]) == "jcode":
            tools = []
        stage = load_stage(args.stage)
        grouped = args.group is not None or args.task is not None
        group_options = {"group": args.group, "task": args.task} if grouped else {}
        rounds = args.fix_rounds if args.fix_rounds is not None else workers.cfg.auto_fix_rounds
        # Task 8: the automatic loop selection reads the effective checks — the
        # project's defaults (resolved through any preset role) merge in start()
        # too — so project-only checks start a loop with positive fix rounds,
        # while zero rounds keeps a plain checked call. The stage itself is
        # passed on unmerged; start() does the (idempotent) merge once.
        if args.review_spec is not None or (rounds > 0 and effective_checks(Folder(args.folder).root, stage)):
            # Task 3: a loop feeds failed checks and blocking findings back to
            # the same worker; everything else is a plain call, unchanged.
            result = loops.start(args.folder, stage, tools, args.requires, args.cwd, args.grant,
                                 mode=args.mode, review_spec=args.review_spec, rounds=rounds,
                                 runtime=args.runtime, **group_options,
                                 **({"task_review": not args.no_task_review} if grouped else {}))
        else:
            result = workers.start(args.folder, stage, tools, args.requires, args.cwd, args.grant,
                                   mode=args.mode, runtime=args.runtime, **group_options)
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "started" else NOT_STARTED
    if args.worker_command == "wait":
        ids = [args.call_id, *args.call_ids]
        if len(ids) > 1:
            deadline = time.monotonic() + max(0.0, args.timeout)
            while True:
                statuses = [(ident, loops.wait(ident, 0) if loops.is_loop(ident) else workers.status(ident))
                            for ident in ids]
                ended = next(((ident, status) for ident, status in statuses
                              if status["state"] not in (ACTIVE if not loops.is_loop(ident) else {"running"})), None)
                if ended:
                    args.call_id = ended[0]
                    args.call_ids = []
                    args.timeout = 0
                    return worker_command(args, workers, loops)
                if time.monotonic() >= deadline:
                    print(json.dumps(statuses[0][1], indent=2))
                    return STILL_RUNNING
                time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))
        if loops.is_loop(args.call_id):
            record = loops.wait(args.call_id, args.timeout)
            if args.show and record["state"] != "running":
                print(loops.show(args.call_id))
                return 0
            shown = ("loop_id", "state", "reason", "rounds_used", "rounds_allowed",
                     "first_call", "current_call", "failure")
            print(json.dumps({key: record.get(key) for key in shown}, indent=2))
            return STILL_RUNNING if record["state"] == "running" else 0
        status = workers.wait(args.call_id, args.timeout)
        if args.show and status["state"] not in ACTIVE:
            # Task 2: the manager reads one digest instead of polling and
            # pulling the whole report; a running call is unchanged below.
            print(workers.show(args.call_id))
            return 0
        shown = ("call_id", "title", "state", "complete", "failure", "changed", "ignore_changes")
        extra = ("activity", "retries", "retry_at", "session")  # only when present
        print(json.dumps({key: status.get(key) for key in (*shown, *extra) if key in shown or status.get(key)},
                         indent=2))
        return STILL_RUNNING if status["state"] in ACTIVE else 0
    if args.worker_command == "show":
        if loops.is_loop(args.call_id):
            if args.json:
                print(json.dumps(loops.status(args.call_id), indent=2))
            else:
                print(loops.show(args.call_id, diff=args.diff, trace=args.trace))
            return 0
        if args.json:
            print(json.dumps(workers.status(args.call_id), indent=2))
        else:
            print(workers.show(args.call_id, diff=args.diff, trace=args.trace))
        return 0
    if args.worker_command == "stop":
        if loops.is_loop(args.call_id):
            print(json.dumps(loops.stop(args.call_id), indent=2))
            return 0
        print(json.dumps(workers.stop(args.call_id), indent=2))
        return 0
    if args.worker_command == "resume":
        note = args.note
        if args.note_file:
            note = sys.stdin.read() if args.note_file == "-" else Path(args.note_file).read_text()
        stage = None
        if args.skills is not None:
            _, spec, _ = workers.read(args.call_id)
            stage = {**spec["stage"], "skills": [s.strip() for s in args.skills.split(",") if s.strip()]}
        tools = [s.strip() for s in args.tools.split(",")] if args.tools else None
        if args.tools == "" and (args.runtime or workers.call_runtime(args.call_id)) == "jcode":
            tools = []
        result = workers.resume(args.call_id, note, stage=stage, tools=tools, runtime=args.runtime)
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "started" else NOT_STARTED
    if args.worker_command == "schema":
        print(json.dumps(role_report_schema(args.role), indent=2))
        return 0
    if args.worker_command == "review":
        skills = None if args.skills is None else [s.strip() for s in args.skills.split(",") if s.strip()]
        if args.group:
            if not args.final or args.call_id or args.base_call:
                raise ValueError("--group requires --final and cannot be combined with a call or --base-call")
            result = workers.review_group(Path.cwd(), args.group, args.spec, skills=skills, runtime=args.runtime)
        else:
            if not args.call_id:
                raise ValueError("review needs a call id or --final --group")
            result = workers.review(args.call_id, args.spec, final=args.final, base_call=args.base_call, skills=skills,
                                    runtime=args.runtime)
        print(json.dumps(result, indent=2))
        # An OCR review already ran to completion in-command: "reviewed" is a
        # normal outcome; a held review still needs the manager (Task 8b).
        return 0 if result["status"] in ("started", "reviewed") else NOT_STARTED
    if args.worker_command == "prune":
        print(json.dumps(workers.prune(args.folder, args.older_than, args.dry_run), indent=2))
        return 0
    if args.worker_command == "diff":
        print(workers.since(args.call_id, stat=args.stat))
        return 0
    if args.all:
        folder = None
    else:
        folder = args.folder or Path.cwd()
        try:
            Folder(folder)
        except ValueError:
            folder = None  # outside every repository: list everything
    print(json.dumps(workers.list(folder), indent=2))
    return 0


def run_usage(args, workers):
    """`usage`: the one function both surfaces dispatch (headless imports it)."""
    print(json.dumps(workers.usage(refresh=args.refresh), indent=2))
    return


def run_skills(args, cfg, store):
    """`skills`: role-eligible expertise, inspected without activation."""
    folder = Folder(args.folder)
    resolver = Integrations(cfg, store.root)
    entries, project, warnings = resolver.task_catalogue(folder.path, folder.root, args.role)
    if args.action == "inspect":
        entry = next((e for e in entries if e["id"] == args.skill_id), None)
        if not entry:
            raise ValueError("Choose an available skill ID from skills list")
        print(json.dumps({**entry, "instructions": body(Path(entry["path"]) / "SKILL.md")}, indent=2))
    else:
        print(json.dumps({"role": args.role, "project_root": project["root"], "skills": entries,
                          "warnings": warnings, "baseline": ["ponytail", "pi-memory", "pi-mcp-adapter"] if args.role == "worker" else ["ponytail", "using-superpowers"]}, indent=2))
    return


def session_identity(args, home):
    """The identity `session start` enrolls: the host session the caller
    passed (or the environment names), plus the folder and profile facts the
    controller can derive offline."""
    derived = derive_identity() or {}
    host_session_id = args.host_session_id or derived.get("host_session_id")
    if not host_session_id:
        raise ValueError("No host session id in the environment; pass --host-session-id "
                         "(the host session identity is what makes enrollment idempotent)")
    host = args.host or derived.get("host") or "unknown"
    try:
        folder = Folder(args.folder)
        # worktree is the repository ROOT (the git toplevel), not the folder
        # argument: that is what Folder.lock keys and the standalone hook's
        # enrollment marker looks up, so a session started from any
        # subdirectory is found from every other path of the repository.
        worktree, repository_id = str(folder.root), repository_identity(folder)
        branch = run_git(folder.root, "branch", "--show-current") or None
        head = run_git(folder.root, "rev-parse", "HEAD")
    except (ValueError, OSError, RuntimeError):
        worktree = repository_id = branch = head = None
    config = home / "config.json"
    try:
        profile_hash = hashlib.sha256(config.read_bytes()).hexdigest()
    except OSError:
        profile_hash = None
    return {"host": host, "host_session_id": host_session_id, "job_id": args.job_id,
            "repository_id": repository_id, "worktree": worktree, "branch": branch,
            "head": head, "profile_hash": profile_hash}


def session_command(args, home, store):
    """`session start|status`: enroll (idempotently) or report the session."""
    contexts = ContextStore(store)
    if args.session_command == "start":
        print(json.dumps(contexts.open_session(session_identity(args, home)), indent=2))
        return 0
    session = contexts.current_session()
    if session is None:
        print(json.dumps({"session": None, "events": 0, "last_seq": None,
                          "imports": [], "spool": None}))
        return 0
    session_id = session["session_id"]
    imports = []
    for key, value in store.db.execute(
            "SELECT key, value FROM meta WHERE key LIKE ? ORDER BY key",
            (f"context_import:{session_id}:%",)):
        try:
            record = json.loads(value)
        except ValueError:
            continue
        imports.append({"host": record.get("host"), "path": record.get("path"),
                        "cursor": record.get("cursor"),
                        "completeness": record.get("completeness"),
                        "imported_at": record.get("imported_at")})
    # Task 5: the context-pressure line (stderr, so command stdout stays
    # machine-parseable — the same rule as the compaction notice) and the
    # current policy decision, carried in the JSON as `context_pressure`.
    pressure = context_policy.pressure_status(store)
    print(json.dumps({"session": session, **contexts.event_stats(session_id),
                      "imports": imports,
                      "spool": store.meta(f"context_spool:{session_id}"),
                      "context_pressure": pressure,
                      "compaction_reinjection": {
                          host: host_context.compaction_reinjection_state(host)
                          for host in host_context.SUPPORTED_HOSTS}}, indent=2))
    if pressure:
        print(pressure["line"], file=sys.stderr)
    return 0


def events_import_command(args, home, store):
    """`events import --host HOST --source PATH` (Task 2b): import
    the visible host messages of one transcript into the current session,
    idempotently, and print counts and completeness."""
    contexts = ContextStore(store)
    session = contexts.current_session()
    if session is None:
        raise ValueError("No enrolled interactive context session; start one with "
                         "`trypulacion interactive session start`")
    session_id = session["session_id"]
    source = Path(args.source)
    try:
        resolved = str(source.resolve())
    except OSError:
        resolved = str(source)
    key = f"context_import:{session_id}:{args.host}:{resolved}"
    state = store.meta(key) or {}
    result = host_context.import_events(
        args.host, source, state.get("cursor"),
        artifact_dir=store.root / "context" / "artifacts")
    counts = {}
    for event in result["events"]:
        # Session-scoped event ids: the same transcript may feed two sessions.
        contexts.append_event(session_id,
                              {**event, "event_id": f"{session_id}:{event['event_id']}"})
        counts[event["kind"]] = counts.get(event["kind"], 0) + 1
    # Task 5: the imported range's newest usage telemetry becomes one bounded
    # host_usage event — numbers and their sources only, under redaction-safe
    # key names (the context store redacts "token"-named keys), idempotent by
    # the byte offset the measurement came from — so the compaction-pressure
    # policy reads host telemetry, never byte counts.
    usage = result.get("usage")
    usage_payload = None
    if isinstance(usage, dict):
        usage_payload = context_policy.usage_payload(usage)
        identity_values = result["cursor"]
        contexts.append_event(session_id, {
            "kind": "host_usage",
            "event_id": f"{session_id}:{args.host}:host_usage:"
                        f"{identity_values['dev']}-{identity_values['ino']}-"
                        f"{identity_values['head']}@{usage.get('source_offset')}",
            "source": args.host, "authority": False, "payload": usage_payload,
            "timestamp": usage.get("measured_at") or time.time(),
            "source_cursor": f"{source.name}:{usage.get('source_offset')}"})
    completeness = dict(result["completeness"])
    completeness["capture"] = host_context.prompt_hook_state(args.host)
    if completeness["capture"].get("limitation"):
        completeness.setdefault("limitations", []).append(completeness["capture"]["limitation"])
        completeness["complete"] = False
    store.set_meta(key, {"host": args.host, "path": resolved,
                         "cursor": result["cursor"], "completeness": completeness,
                         "imported_at": time.time()})
    print(json.dumps({"imported": len(result["events"]), "counts": counts,
                      "usage": (context_policy.usage_of_payload(usage_payload)
                                if usage_payload else None),
                      "cursor": result["cursor"], "completeness": completeness}, indent=2))
    return 0


def events_command(args, home, store):
    """`events --after N [--limit M]`: bounded, ordered event replay; or
    `events import ...`: host transcript import (Task 2b)."""
    if getattr(args, "events_command", None) == "import":
        return events_import_command(args, home, store)
    if args.after is None:
        raise ValueError("events needs --after N (or `events import --host ... --source ...`)")
    contexts = ContextStore(store)
    session_id = args.session_id
    if not session_id:
        current = contexts.current_session()
        session_id = current["session_id"] if current else None
    if not session_id or contexts.session(session_id) is None:
        raise ValueError("No enrolled interactive context session; start one with "
                         "`trypulacion interactive session start`")
    print(json.dumps(contexts.events_after(session_id, args.after, args.limit), indent=2))
    return 0


def state_command(args, home, store):
    """`interactive state [--json]` (Task 4): build a fresh authoritative
    snapshot for the enrolled session, validate the session's repository and
    worktree against the current folder, report profile drift as a visible
    line, print the block (or the record), record a `state_restored`
    controller event with the snapshot id and digest, and refresh the hook's
    state file. Without an enrolled session it says so and prints the
    authority part for the current folder anyway."""
    from . import restore
    contexts = ContextStore(store)
    session = contexts.current_session()
    folder = Folder(args.folder)
    drift = None
    if session is None:
        print("No enrolled interactive context session; authoritative harness "
              "state for this folder only (enroll one with `trypulacion "
              "interactive session start`).")
        record = {"schema_version": restore.STATE_SCHEMA_VERSION,
                  "snapshot_id": uuid.uuid4().hex[:12], "session_id": None,
                  "covered_through_seq": None,
                  "repository_id": repository_identity(folder),
                  "worktree": str(folder.root),
                  "snapshot": None, "tree": None, "profile_hash": None,
                  "authority": restore.state_authority(store, str(folder.root)),
                  "unresolved_user_requests": [], "evidence_refs": [],
                  "memory_refs": restore.memory_refs(str(folder.root), cfg=getattr(store, "cfg", None)),
                  "graph_binding": None}
        record["digest"] = restore.digest_of(record)
        record["created_at"] = time.time()
        if args.json:
            print(json.dumps(record, indent=2, default=str))
        else:
            print(restore.render(record), end="")
        return 0
    session_id = session["session_id"]
    worktree = str(folder.root)
    repository_id = repository_identity(folder)
    mismatch = []
    if session.get("repository_id") and session["repository_id"] != repository_id:
        mismatch.append(f"repository {session['repository_id']} (session) != "
                        f"{repository_id} (folder)")
    if session.get("worktree") and not _same_worktree(session["worktree"], worktree):
        mismatch.append(f"worktree {session['worktree']} (session) != "
                        f"{worktree} (folder)")
    if mismatch:
        raise ValueError("The enrolled session belongs to another checkout: "
                         + "; ".join(mismatch)
                         + ". Run `trypulacion interactive state` from that folder, "
                           "or enroll this one with `interactive session start`.")
    stored = restore.refresh_current(store, session_id)
    current_hash = stored.get("profile_hash")
    if session.get("profile_hash") and current_hash != session["profile_hash"]:
        drift = (f"profile drift: current profile hash {current_hash} differs from "
                 f"the session's {session['profile_hash']}; the launch configuration "
                 f"changed since enrollment")
    contexts.append_event(session_id, {
        "kind": "state_restored", "event_id": f"{session_id}:state_restored:"
                                               f"{stored['snapshot_id']}",
        "source": "controller", "authority": True,
        "payload": {"snapshot_id": stored["snapshot_id"], "digest": stored["digest"]}})
    if args.json:
        print(json.dumps(stored, indent=2, default=str))
    else:
        if drift:
            print(drift)
        print(restore.render(stored), end="")
    return 0


def _same_worktree(first, second):
    """Whether two worktree spellings name the same place (realpaths: the
    host's TMPDIR is a symlinked /var/folders path)."""
    try:
        return os.path.realpath(str(first)) == os.path.realpath(str(second))
    except (OSError, ValueError):
        return str(first) == str(second)


def accept_command(args, cfg, home, store, workers=None):
    """`interactive accept --stage ID [--commit REV]` (Task 7a): record the
    acceptance controller event (Task 4's acceptance-type event) for the
    enrolled session and queue the accepted snapshot's Graphify refresh
    through the maintenance queue. ``--commit`` defaults to HEAD and is
    resolved to a commit id; an unknown revision is refused. ``--review``
    (Task 8b) additionally ties the acceptance to that review call's
    reviewed tree — a mismatched tree is refused — and records an OCR
    review's specification acceptance as the manager's. Prints the
    queued task (or the status dict a busy repository answers)."""
    from .context import controller_event
    from .maintenance import MaintenanceQueue
    contexts = ContextStore(store)
    session = contexts.current_session()
    if session is None:
        raise ValueError("No enrolled interactive context session; enroll one with "
                         "`trypulacion interactive session start`")
    from .plugins import resolve_plugins
    settings = parse_graphify(resolve_plugins(cfg, session.get("worktree"))["graphify"])
    worktree = session.get("worktree")
    if not isinstance(worktree, str) or not worktree.strip():
        raise ValueError("the enrolled session names no worktree")
    revision = (args.commit or "HEAD").strip()
    try:
        commit = run_git(worktree, "rev-parse", "--verify", f"{revision}^{{commit}}")
    except (RuntimeError, OSError) as exc:
        raise ValueError(f"unknown commit {revision!r} in {worktree}: {exc}") from exc
    # Task 8b: --review ties this acceptance to that review's reviewed tree;
    # a mismatched tree is refused outright, and an OCR review's acceptance
    # records the specification acceptance the review itself never decided.
    review_payload = None
    specification_acceptance = None
    if getattr(args, "review", None):
        if workers is None:
            raise ValueError("--review needs the worker calls service")
        reviewed_tree, report = workers.reviewed_tree(args.review.strip())
        try:
            accepted_tree = run_git(worktree, "rev-parse", f"{commit}^{{tree}}")
        except (RuntimeError, OSError) as exc:
            raise ValueError(f"the accepted commit {commit} has no readable tree: {exc}") from exc
        if accepted_tree != reviewed_tree:
            raise ValueError(f"mismatched tree: review {args.review} reviewed tree "
                             f"{reviewed_tree}, but commit {commit} is tree {accepted_tree}; "
                             "start a fresh review covering the current work")
        backend = "ocr" if report.get("backend") == "ocr" else "pi"
        review_payload = {"call": args.review.strip(), "backend": backend,
                          "reviewed_tree": reviewed_tree}
        if backend == "ocr":
            specification_acceptance = "manager"
    stage_id = args.stage.strip()
    seq = controller_event(store, "stage_accepted", subject=stage_id,
                            payload={"stage": stage_id, "commit": commit,
                                     "interactive": True,
                                     **({"review": review_payload} if review_payload else {}),
                                     **({"specification_acceptance": specification_acceptance}
                                        if specification_acceptance else {})})
    session_id = session["session_id"]
    payload = {"stage": stage_id, "commit": commit,
               "accepted_event_seq": seq, "session": session_id}
    if review_payload:
        payload["review"] = review_payload
    if specification_acceptance:
        payload["specification_acceptance"] = specification_acceptance
    if not settings.enabled:
        payload["status"] = "accepted"
        print(json.dumps(payload, indent=2, default=str))
        return 0
    from . import graph_bridge
    if graph_bridge.ensure(cfg, worktree) is None:
        payload["status"] = "accepted"
        print(json.dumps(payload, indent=2, default=str))
        return 0
    last = contexts.event_stats(session_id).get("last_seq") or seq or 0
    queue = MaintenanceQueue(cfg, store)
    result = queue.enqueue_stage(session_id, stage_id, commit, last)
    payload.update({key: result[key] for key in ("task_id", "state", "requested_outputs",
                                                 "deduplicated") if key in result}
                   if isinstance(result, dict) else {})
    if not isinstance(result, dict) or "task_id" not in result:
        payload["status"] = (result or {}).get("status", "failed")
        payload["reason"] = (result or {}).get("reason")
    print(json.dumps(payload, indent=2, default=str))
    return 0 if "task_id" in payload or payload.get("status") == "folder_busy" else 1


def dispatch(args, cfg, home, store, workers):
    """Run an interactive-surface command; returns the process exit code.

    Both the legacy top-level names and the ``interactive`` group arrive
    here over the one Store/WorkerCalls pair built by ``main``.
    """
    command = resolve(args)
    if command == "worker":
        return worker_command(args, workers, FixLoops(workers))
    if command == "graph":
        if args.graph_command == "prune":
            return graph_prune_command(args, cfg, home, store)
        return graph_prepare_command(args, cfg, home, store)
    if command == "usage":
        return run_usage(args, workers)
    if command == "session":
        return session_command(args, home, store)
    if command == "events":
        return events_command(args, home, store)
    if command == "state":
        return state_command(args, home, store)
    if command == "accept":
        return accept_command(args, cfg, home, store, workers)
    return run_skills(args, cfg, store)


# ------------------------------------------------------------ graph context


def graph_readonly_command(args, cfg, home) -> int:
    """`graph status` and `graph query`: pure reads, never a runtime write."""
    from .plugins import resolve_plugins
    project = project_root_of(args.folder if args.graph_command == "status" else Path.cwd())
    settings = parse_graphify(resolve_plugins(cfg, project)["graphify"])
    if args.graph_command == "status" and not settings.enabled:
        payload = {"command": "graph status", "enabled": False,
                   "configured": {"python": settings.python,
                                  "query_budget_tokens": settings.query_budget_tokens,
                                  "query_max_bytes": settings.query_max_bytes,
                                  "query_timeout_seconds": settings.query_timeout_seconds,
                                  "build_timeout_seconds": settings.build_timeout_seconds},
                   "supported_versions": [], "installed_version": None, "tested_version": False,
                   "runtime": str(paths.state_root(home)), "bindings": [], "artifacts": []}
        try:
            folder = Folder(args.folder)
        except (ValueError, OSError) as exc:
            payload.update(folder=str(args.folder), scope=None, repository=None, folder_error=str(exc))
        else:
            payload.update(folder=str(folder.path), scope=folder.relative,
                           repository=repository_identity(folder))
        print(json.dumps(payload, indent=2))
        return 0
    if not settings.enabled:
        raise ValueError("graphify is disabled (plugins.graphify.enabled)")
    from .graph_bridge import _backend
    backend = _backend(cfg, project)
    graph_query = backend.query
    GraphifyAdapter = backend.adapter.GraphifyAdapter
    GraphifyError = backend.adapter.GraphifyError
    SUPPORTED_GRAPHIFY_VERSIONS = backend.adapter.SUPPORTED_GRAPHIFY_VERSIONS
    if args.graph_command == "query":
        # The operator's interpreter, never one named inside the binding file.
        result = graph_query.run_query(
            args.binding, question=args.question, seeds=args.seeds, mode=args.mode,
            depth=args.depth, budget_tokens=args.budget_tokens, max_bytes=args.max_bytes,
            python=settings.python)
        print(json.dumps(result, indent=2))
        return 0
    runtime = paths.state_root(home)
    payload = {
        "command": "graph status",
        "enabled": settings.enabled,
        "configured": {
            "python": settings.python,
            "query_budget_tokens": settings.query_budget_tokens,
            "query_max_bytes": settings.query_max_bytes,
            "query_timeout_seconds": settings.query_timeout_seconds,
            "build_timeout_seconds": settings.build_timeout_seconds,
        },
        "supported_versions": list(SUPPORTED_GRAPHIFY_VERSIONS),
        "installed_version": None,
        "tested_version": False,
        "runtime": str(runtime),
    }
    try:
        installed = GraphifyAdapter(python=settings.python).version()
    except GraphifyError:
        installed = None
    payload["installed_version"] = installed
    payload["tested_version"] = installed in SUPPORTED_GRAPHIFY_VERSIONS
    try:
        folder = Folder(args.folder)
    except (ValueError, OSError) as exc:
        payload.update({"folder": str(args.folder), "scope": None, "repository": None,
                        "folder_error": str(exc), "bindings": [], "artifacts": []})
    else:
        repository_id = repository_identity(folder)
        payload.update({
            "folder": str(folder.path),
            "scope": folder.relative,
            "repository": repository_id,
            "bindings": graph_known_bindings(runtime, repository_id, folder.relative),
            "artifacts": graph_known_artifacts(runtime, repository_id, folder.relative),
        })
    print(json.dumps(payload, indent=2))
    return 0


def graph_prune_command(args, cfg, home, store) -> int:
    """`graph prune`: the retention plan, and without ``--dry-run`` the deletion.

    Both paths share one decision function (:func:`agent_harness.graph.
    retention_plan` through :meth:`GraphStore.prune`), so the preview is
    exactly what a real run deletes. The real run holds the prune-wide flock
    (a concurrent prune reports ``busy`` and deletes nothing), renames every
    deleted artifact into ``graphs/.trash`` under its build lock with fresh
    re-checks, and then removes bindings, stale staging, leftover trash, lock
    files of deleted graphs and empty scope directories — never touching
    anything outside ``<runtime>/graphs/``.
    """
    from .plugins import resolve_plugins
    settings = parse_graphify(resolve_plugins(cfg, project_root_of(Path.cwd()))["graphify"])
    if not settings.enabled:
        raise ValueError("graphify is disabled (plugins.graphify.enabled)")
    from . import graph_bridge
    if graph_bridge.ensure(cfg, project_root_of(Path.cwd())) is None:
        raise ValueError("graphify is disabled (plugins.graphify.enabled)")
    graphs = GraphStore(store.root, settings)
    from .maintenance import stage_export_retention
    report = graphs.prune(graph_retention_references(store), time.time(),
                          args.older_than, dry_run=args.dry_run,
                          export_tasks=stage_export_retention(cfg, store))
    print(json.dumps(report, indent=2))
    return 0


def graph_prepare_command(args, cfg, home, store) -> int:
    """`graph prepare`: the controller operation (runtime locks and claims)."""
    from .plugins import resolve_plugins
    settings = parse_graphify(resolve_plugins(cfg, project_root_of(args.folder))["graphify"])
    if not settings.enabled:
        raise ValueError("graphify is disabled (plugins.graphify.enabled)")
    from . import graph_bridge
    if graph_bridge.ensure(cfg, project_root_of(args.folder)) is None:
        raise ValueError("graphify is disabled (plugins.graphify.enabled)")
    try:
        folder = Folder(args.folder)
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "invalid_folder", "reason": str(exc)}, indent=2))
        return 0
    owner = store.claim(folder.root)
    if owner:
        print(json.dumps({"status": "folder_busy", "holder": {"job": owner},
                          "reason": f"Headless job {owner} owns this repository; wait for it or `adopt` it"},
                          indent=2))
        return 0
    graphs = GraphStore(paths.state_root(home), settings)
    result = graphs.prepare(folder, scope=args.scope)
    payload = {"status": result["status"]}
    for key in ("reason", "holder", "graph_id", "reused"):
        if key in result:
            payload[key] = result[key]
    if result["status"] == "ready":
        binding_path = graphs.write_binding(result)
        payload.update({
            "artifact": result["artifact"],
            "snapshot": result["binding"]["snapshot"],
            "tree": result["binding"]["tree"],
            "binding": str(binding_path),
            "coverage": result["coverage"],
            "hint": f"query it: trypulacion graph query --binding {binding_path} --question 'QUESTION'",
        })
    print(json.dumps(payload, indent=2))
    return 0


