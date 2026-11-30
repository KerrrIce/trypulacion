"""The headless job interface: parsing and dispatch only.

This module owns the commands that queue and drive headless jobs and the
background runner. ``trypulacion headless <command>`` and the legacy
top-level names below parse through the same builders and dispatch through
the same handler code; the one Store, lock registry and runtime are
constructed by :func:`agent_harness.cli.main`, never here.

Top-level commands this surface owns (also reachable as
``trypulacion headless <command>``):
    `submit` — queue a headless job in a folder, edited in place
    `answer` — answer a job waiting for user context or an approved specification
    `run` — execute runnable jobs; optionally remain awake for resets
    `start` — run the headless manager in the background
    `stop` — stop the background manager
    `status` — jobs, the usage timer and pending approvals
    `logs` — the durable event export
    `approvals` — requests that wait for the user's decision
    `approve` — approve a request (only on the user's explicit yes)
    `deny` — deny a request
    `pause` — hold a job at the next scheduler boundary
    `retry` — requeue a held job and reset its revision count
    `cancel` — stop a job for good and free its repository
    `adopt` — hand a job to an interactive session; frees its repository
    `release` — hand an adopted job back to the headless manager
    `switch` — change a job's supervisor from its next decision on

Shared with the interactive surface (both names dispatch the one function
``interactive.run_usage``):
    `usage` — show whether the worker account is usable
"""
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import check_supervisor, parse_supervisor, project_root_of, supervisor_specs
from . import interactive
from .runner import start_runner, stop_runner

# The job controls share one handler; they differ only by name.
CONTROLS = ("pause", "retry", "cancel", "adopt", "release")
# The job commands, dispatched through dispatch() with providers and Engine.
COMMANDS = frozenset({"submit", "answer", "run", "status", "logs", "approvals",
                      "approve", "deny", *CONTROLS, "switch"})
# The runner controls, dispatched before any Engine is constructed.
RUNNER_COMMANDS = frozenset({"start", "stop"})
# `usage` is shared with the interactive surface: both names dispatch this
# one function, owned by the interactive surface.
run_usage = interactive.run_usage
GROUP_HELP = ("Headless job surface: submit, the runner, job status, approvals "
              "and the job controls (aliases of the top-level names)")


def add_supervisor_options(parser, required=False):
    parser.add_argument("--supervisor", choices=("claude", "codex"), required=required,
                        help="Supervisor provider (default: config)")
    parser.add_argument("--model", help="Supervisor model (default: config for that provider)")
    parser.add_argument("--effort", help="Supervisor thinking effort (default: config for that provider)")


def chosen_supervisor(cfg, provider, model, effort, project_root=None):
    """The supervisor named on the command line, completed from the effective
    manager role (item 8b: identical to the old keys when no roles are set).
    `project_root` applies the project's roles when the caller knows them."""
    if not (provider or model or effort):
        return None
    manager, fallback = supervisor_specs(cfg, project_root=project_root)
    known = next((spec for spec in (manager, fallback) if spec and spec["provider"] == (provider or manager["provider"])), {})
    spec = {"provider": provider or manager["provider"], "model": model or known.get("model"),
            "effort": effort or known.get("effort")}
    return check_supervisor(spec, "supervisor", allow_cli_default=True)


def apply_now(store, engine):
    """Apply operator controls at once when no runner holds the runtime."""
    try:
        with store.lock():
            engine.apply_controls()
        return True
    except RuntimeError:
        return False


def job_summary(job, cfg):
    def name(spec):
        return f"{spec['provider']}/{spec['model'] or 'CLI default'}@{spec['effort'] or 'CLI default'}" if spec else None

    stage = (f"{min(job['stage_index'] + 1, len(job['stages']))}/{len(job['stages'])}" if job["stages"] and job["status"] != "completed"
             else f"{len(job['stages'])}/{len(job['stages'])}" if job["stages"] else "planning")
    resume = job.get("resume_at")
    return {"id": job["id"], "status": job["status"], "phase": job["phase"], "stage": stage,
            "folder": job["folder"], "supervisor": name(job["supervisor"]),
            "failover": None if job.get("pinned") else name(job.get("failover")),
            "last_answered_by": name(job.get("answered_by")), "worker_call": job.get("worker_call"),
            "reason": job.get("pause_reason") if job["status"].startswith("paused") else None,
            "resume_at": datetime.fromtimestamp(resume, ZoneInfo(cfg.timezone)).isoformat() if resume else None}


def _add_submit(sub):
    submit = sub.add_parser("submit", help="Queue a headless job in a folder, edited in place",
                            description="When a job is ready to queue, checks each selected supervisor with one small model call.")
    submit.add_argument("objective")
    submit.add_argument("--folder", "--repo", dest="folder", type=Path, default=Path.cwd(),
                        help="Folder inside a Git repository (default: current directory)")
    add_supervisor_options(submit)
    submit.add_argument("--failover", metavar="PROVIDER:MODEL:EFFORT",
                        help="Supervisor to use while the first one's account is drained (default: config)")
    submit.add_argument("--pinned", action="store_true", help="Never fail over; wait for this supervisor")
    submit.add_argument("--plan", type=Path, help="Stages planned elsewhere (JSON); skips the plan phase")
    submit.add_argument("--spec", type=Path, help="Approved specification for an integrated job")


def _add_answer(sub):
    answer = sub.add_parser("answer", help="Answer a job waiting for user context or an approved specification")
    answer.add_argument("job_id")
    answer.add_argument("--text", default="")
    answer.add_argument("--spec", type=Path)


def _add_run(sub):
    run = sub.add_parser("run", help="Execute runnable jobs; optionally remain awake for resets")
    run.add_argument("--watch", action="store_true")


def _add_start(sub):
    sub.add_parser("start", help="Run the headless manager in the background")


def _add_stop(sub):
    sub.add_parser("stop", help="Stop the background manager")


def _add_status(sub):
    status = sub.add_parser("status", help="Jobs, the usage timer and pending approvals")
    status.add_argument("--full", action="store_true", help="Print complete job records")


def _add_logs(sub):
    logs = sub.add_parser("logs")
    logs.add_argument("--tail", type=int, default=20)


def _add_controls(sub):
    for command, help_text in (("pause", "Hold a job at the next scheduler boundary"),
                               ("retry", "Requeue a held job and reset its revision count"),
                               ("cancel", "Stop a job for good and free its repository"),
                               ("adopt", "Hand a job to an interactive session; frees its repository"),
                               ("release", "Hand an adopted job back to the headless manager")):
        cmd = sub.add_parser(command, help=help_text)
        cmd.add_argument("job_id")


def _add_switch(sub):
    switch = sub.add_parser("switch", help="Change a job's supervisor from its next decision on")
    switch.add_argument("job_id")
    add_supervisor_options(switch, required=True)


def _add_approvals(sub):
    approvals = sub.add_parser("approvals", help="Requests that wait for the user's decision")
    approvals.add_argument("--all", action="store_true", help="Include decided requests")


def _add_approve(sub):
    approve = sub.add_parser("approve", help="Approve a request (only on the user's explicit yes)")
    approve.add_argument("approval_id")
    approve.add_argument("--remember", action="store_true", help="Approve this package or path for every job")


def _add_deny(sub):
    deny = sub.add_parser("deny", help="Deny a request")
    deny.add_argument("approval_id")
    deny.add_argument("--note", help="Why, for the manager's next decision")


def add_commands(sub):
    """The legacy top-level headless commands (moved verbatim)."""
    _add_submit(sub)
    _add_answer(sub)
    _add_run(sub)
    _add_start(sub)
    _add_stop(sub)
    _add_status(sub)
    _add_logs(sub)
    _add_controls(sub)
    _add_switch(sub)
    _add_approvals(sub)
    _add_approve(sub)
    _add_deny(sub)


def add_group(sub):
    """The `headless` group: the same builders, the same handlers."""
    group = sub.add_parser("headless", help=GROUP_HELP)
    inner = group.add_subparsers(dest="headless_command", required=True)
    add_commands(inner)
    interactive.add_usage(inner)  # shared: dispatches interactive.run_usage


def resolve(args):
    """The legacy-equivalent command name for a parsed argv."""
    return args.headless_command if args.command == "headless" else args.command


def dispatch_runner(args, home, store):
    """`start`/`stop`: the background runner, before any Engine exists."""
    command = resolve(args)
    args.command = command  # handlers and events record the semantic command
    if command == "start":
        result = start_runner(home, store)
        print(json.dumps(result, indent=2))
        return 1 if result["status"] == "failed" else 0
    print(json.dumps(stop_runner(home, store), indent=2))
    return None


def dispatch(args, cfg, home, store, workers, providers, engine):
    """Run a headless-surface job command; returns the process exit code.

    Both the legacy top-level names and the ``headless`` group arrive here
    over the one Store/WorkerCalls/providers/Engine set built by ``main``.
    """
    command = resolve(args)
    args.command = command  # handlers and events record the semantic command
    if command == "submit":
        plan = json.loads(args.plan.read_text()) if args.plan else None
        failover = parse_supervisor(args.failover) if args.failover else "default"
        job = engine.add(args.objective, args.folder,
                         chosen_supervisor(cfg, args.supervisor, args.model, args.effort,
                                           project_root=project_root_of(args.folder)),
                         failover, args.pinned, plan, args.spec)
        print(json.dumps(job_summary(job, cfg), indent=2))
    elif command == "answer":
        print(json.dumps(job_summary(engine.answer(args.job_id, args.text, args.spec), cfg), indent=2))
    elif command == "run":
        engine.run(watch=args.watch)
        print(json.dumps([job_summary(job, cfg) for job in store.jobs()], indent=2))
    elif command == "status":
        timer = store.meta("timer")
        if timer:
            timer["local_time"] = datetime.fromtimestamp(timer["at"], ZoneInfo(cfg.timezone)).isoformat()
        jobs = store.jobs() if args.full else [job_summary(job, cfg) for job in store.jobs()]
        print(json.dumps({"profile": cfg.profile, "timer": timer, "jobs": jobs,
                          "pending_approvals": store.approvals(status="pending")}, indent=2))
    elif command == "logs":
        store.export_events()
        print("\n".join((store.root / "events.jsonl").read_text().splitlines()[-max(1, args.tail):]))
    elif command in (*CONTROLS, "switch"):
        job = store.get(args.job_id)
        if job["status"] in ("completed", "cancelled"):
            raise ValueError(f"Job {job['id']} is {job['status']}")
        control = args.command
        if args.command == "switch":
            spec = chosen_supervisor(cfg, args.supervisor, args.model, args.effort,
                                     project_root=project_root_of(job["folder"]))
            engine.validate_supervisors([spec])
            control = {"action": "switch", "supervisor": spec}
        store.set_meta(f"control_{job['id']}", control)
        store.event("job_control_requested", job_id=job["id"], action=args.command)
        applied = apply_now(store, engine)
        print(f"{args.command} " + ("applied" if applied else "requested; a running manager applies it at "
                                                              "the next scheduler boundary"))
    elif command == "approvals":
        print(json.dumps(store.approvals() if args.all else store.approvals(status="pending"), indent=2))
    elif command in ("approve", "deny"):
        if os.environ.get("AGENT_MANAGER_JOB"):
            raise ValueError("Only the user decides approvals; they cannot be decided from inside a job")
        approval = next((a for a in store.approvals() if a["id"] == args.approval_id), None)
        if not approval:
            raise ValueError(f"Unknown approval {args.approval_id}")
        if args.command == "deny":
            store.decide_approval(approval["id"], "denied", args.note)
        else:
            store.decide_approval(approval["id"], "approved", "remembered" if args.remember else None)
            if args.remember:
                key, value = (("packages", approval["payload"]["package"]) if approval["kind"] == "install"
                              else ("paths", approval["payload"]["path"]))
                cfg.standing_grants[key] = list(dict.fromkeys([*cfg.standing_grants[key], value]))
                cfg.save(home / "config.json")
        print(f"{args.command}d {approval['id']}; the job resumes at the next scheduler step")
    return None
