"""The headless manager: jobs in folders edited in place, run unattended.

Each job's supervisor is a model the user chose. It works in the folder with tools,
inside the write boundary, and decides; every stage goes to the fixed GLM-5.3
worker, whose calls run detached and sandboxed (worker.py). A job stops while the
worker's account, or every supervisor account it may use, is drained, and the timer
wakes it at the earliest moment it could run again.
"""
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .config import (BINARY_RE, PACKAGE_RE, WORKER_TOOLS, check_supervisor, effective_roles,
                     supervisor_specs, wake_greeting, worker_runtime_identities)
from .context import controller_event, short
from .contract import (PLAN_INSTRUCTION, PLAN_SCHEMA, REVIEW_INSTRUCTION, REVIEW_SCHEMA, manager_prompt,
                       STAGE_SCHEMA, load_report_template, validate)
from .docs import commit_docs
from .folder import REF_PREFIX, Folder
from .graph_bridge import GraphStore
from .graph_config import parse_graphify
from .gate import record_exhaustion, retire_cooldown, worker_account
from . import manager_profile
from .providers import ProviderError, loads_lenient
from .sandbox import Boundary, BoundaryError, check_grant
from .worker import ACTIVE, install_tool
from .integrations import Integrations, IntegrationError
from .runtimes import get as get_runtime, worker_names
from .runtimes.codex import quota_window  # noqa: F401  (moved there in 8a-2; re-exported for the historic import path)

# A dropped connection is not a verdict on the work; retry a bounded number of
# times before giving up and requiring an operator.
TRANSIENT_MAX_ATTEMPTS = 5
# How much of a stage's diff the manager is shown, and therefore the largest diff
# the acceptance gate lets through. The two MUST stay equal: the gate exists to
# refuse work the manager could not see. A UI-bearing stage runs past 150k
# characters; at 100k such a stage could never be accepted, because the diff is
# measured from a fixed stage base and every retry only grew it.
DIFF_REVIEW_LIMIT = 400000
TRACE_LINES = 40
MAX_DENIALS = 20

# The fixed helper entry point headless managers run for graph context: the
# same absolute path every payload's query_command names, usable from any
# working directory (agent_harness/resources/graph_query_helper.py).
GRAPH_QUERY_HELPER = Path(__file__).resolve().parent / "resources" / "graph_query_helper.py"
# Fixed instructions carried verbatim in every ready graph payload. Short by
# design: the payload never carries the graph body or its vocabulary, only
# this text plus the command and binding reference.
GRAPH_QUERY_INSTRUCTIONS = (
    "Optional code navigation for this job's indexed code snapshot. Replace the quoted question "
    "in query_command with your own and run it; when a question finds no match, query again with "
    "--seed LABEL using an actual label or file path from earlier results. Results are bounded "
    "navigation hints with source paths, not proof; verify important findings in the source and "
    "with tests. Never build, install or modify graphs. Freshness stale_for_working_tree means "
    "the checkout changed since indexing; results then describe only the indexed snapshot."
)


def graph_query_command(binding) -> str:
    """The fixed bounded-query command every graph reference carries.

    The interpreter is the controller's own ``sys.executable`` and the helper
    is the fixed absolute entry point; a reference names only the binding.
    """
    return shlex.join([sys.executable, str(GRAPH_QUERY_HELPER), "--binding", str(binding)]) \
        + ' --question "..."'

# Statuses that need an operator decision; the scheduler never resumes them itself.
HELD = ("completed", "cancelled", "adopted", "paused_error", "paused_review", "paused_config",
        "paused_manual", "paused_tools", "paused_input")
# Pauses the user should hear about when notify_command is configured.
NOTIFY = ("paused_approval", "paused_error", "paused_review", "paused_config", "paused_tools", "paused_input")

# quota_window (the Codex app-server read's window selection) lives in the
# Codex runtime adapter since stage 8a-2 and is re-exported above for the
# import paths that predate the adapters.


def load_plan(data, default_tools, integrated=False):
    """Stages handed over from an interactive session (`submit --plan`): the
    worker-stage drafts of the skill, plus the optional manager fields."""
    stages = data.get("stages") if isinstance(data, dict) else data
    if not isinstance(stages, list) or not stages:
        raise ValueError('A plan is a non-empty list of stages, or {"stages": [...]}')
    result = []
    for raw in stages:
        if not isinstance(raw, dict):
            raise ValueError("Each planned stage must be an object")
        task = raw.get("task", "")
        if raw.get("context"):
            task = f"{task}\n\nContext: {raw['context']}"
        required = [entry if isinstance(entry, dict) else
                    dict(zip(("binary", "package"), (entry.split(":") + [entry])[:2]))
                    for entry in raw.get("required_tools", [])]
        stage = {"title": raw.get("title", ""), "task": task, "acceptance": raw.get("acceptance", ""),
                 "worker_tools": raw.get("worker_tools") or list(default_tools),
                 "required_tools": required, "worker_cwd": raw.get("worker_cwd", "")}
        # Fresh decisions always carry worker_runtime (the structured-output
        # schemas require it). Supplied plans predate it: a legacy stage is
        # validated against a temporary "pi" placeholder — exactly the
        # historical default — and the saved stage stays without the property,
        # so dispatch keeps using the profile default for it.
        legacy_stage = "worker_runtime" not in raw
        stage["worker_runtime"] = "pi" if legacy_stage else raw["worker_runtime"]
        if integrated or "role" in raw or "skills" in raw:
            from .contract import STAGE_V2_SCHEMA
            stage.update(role=raw.get("role", "implement"), skills=raw.get("skills", []))
            # V2 stages carry their controller-run checks (Task 4); the strict
            # schema makes the field required, [] included.
            if "checks" in raw:
                stage["checks"] = raw["checks"]
            validate(stage, STAGE_V2_SCHEMA)
        else:
            validate(stage, STAGE_SCHEMA)
        if legacy_stage:
            del stage["worker_runtime"]
        result.append(stage)
    return result


class LiveProcessBusy(RuntimeError):
    """A recorded supervisor or greeting process from another command is still alive."""


class Engine:
    def __init__(self, cfg, store, providers, workers, clock=time.time, maintenance=None):
        self.cfg, self.store, self.providers, self.workers, self.clock = cfg, store, providers, workers, clock
        # Task 7a: the maintenance queue for accepted-stage refreshes —
        # injectable (tests, a controller-built queue); None builds it
        # lazily, the first time an acceptance actually refreshes.
        self._maintenance_queue = maintenance
        # Fail before any model call if the worker-report contract is broken.
        load_report_template()
        self.timer = None
        self.integrations = Integrations(cfg, store.root)
        from .workflow import SuperpowersWorkflow
        self.workflow = SuperpowersWorkflow(self)
        self.wakeup = threading.Event()
        self.probe_dir = self.store.root / "supervisor"
        self.probe_dir.mkdir(exist_ok=True)

    # -- supervisors -------------------------------------------------------

    @staticmethod
    def allowed(job):
        """The supervisors a job may use, in order of preference."""
        return [job["supervisor"]] + ([job["failover"]] if job.get("failover") and not job.get("pinned") else [])

    def ready(self, provider):
        """When a provider's account is usable again, or None if it is usable now."""
        now = self.clock()
        timer = (self.store.meta("timer") or {}).get("ready", {}).get(provider) or 0
        account = get_runtime(provider).quota_provider if provider in worker_names() else provider
        cooldown = self.store.meta(f"quota_{account}", {}).get("blocked_until") or 0
        until = max(timer, cooldown)
        return until if until > now else None

    def pick(self, job):
        return next((spec for spec in self.allowed(job) if not self.ready(spec["provider"])), None)

    def providers_in_use(self, extra=()):
        jobs = [job for job in self.store.jobs() if job["status"] not in HELD]
        return {spec["provider"] for job in jobs for spec in self.allowed(job)} | {s["provider"] for s in extra}

    # -- usage -------------------------------------------------------------

    def greet(self, provider, model, effort, purpose):
        self.store.event("wake_quota_probe", provider=provider, model=model, effort=effort, purpose=purpose)
        try:
            self.providers.greet_for_quota(provider, model, effort, self.probe_dir)
        except ProviderError as exc:
            if exc.exhausted:
                record_exhaustion(self.store, self.cfg, provider, exc, self.clock())
            return False
        return True

    def refresh_wake_quota(self, extra=(), folder=None):
        # Every wake greets the effective worker (item 8b): no other account
        # reports its window. `folder` applies the project's roles when the
        # caller knows them (a received job does; a scheduler wake does not).
        greeting = wake_greeting(self.cfg, folder)
        if greeting.get("skip"):
            self.store.event("wake_quota_probe_skipped", reason=greeting["skip"])
        elif self.greet(greeting["provider"], greeting["model"], greeting["effort"],
                      "worker_wake_greeting"):
            retire_cooldown(self.store, greeting["provider"])
        # A Claude window is only reported inside a Claude response; one cheap
        # greeting bootstraps it when no current timestamp exists.
        if "claude" in self.providers_in_use(extra):
            cached = self.store.meta("quota_claude", {})
            known = (self.store.meta("manual_reset_claude") or self.cfg.reset_timestamp("claude")
                     or cached.get("reset_at"))
            if not (known and known > self.clock()):
                self.greet("claude", self.cfg.claude_metadata_probe_model, self.cfg.claude_metadata_probe_effort,
                           "manager_reset_metadata")

    def provider_state(self, provider, now):
        provider = get_runtime(provider).quota_provider if provider in worker_names() else provider
        cached = self.store.meta(f"quota_{provider}", {})
        manual = self.store.meta(f"manual_reset_{provider}") or self.cfg.reset_timestamp(provider)
        manual = manual if manual and manual > now else None
        reset = manual or cached.get("reset_at")
        reset = reset if reset and reset > now else None
        blocked, reported, error = cached.get("blocked_until"), None, None
        # Z.ai publishes no account endpoint; its window comes from greetings and call errors.
        if provider in ("codex", "claude"):
            try:
                raw = self.providers.quota(provider)
                # The runtime adapter normalizes its own read (the Codex
                # app-server windows, Claude's reset/blocked pair).
                discovered, reported = get_runtime(provider).quota_state(raw, self.cfg, now)
                reset = discovered or reset
                # Never clear a known exhaustion early from a different bucket.
                blocked = max(reported or 0, blocked or 0) or None
            except (ProviderError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                error = str(exc)
        blocked = blocked if blocked and blocked > now else None
        ready, estimate = None, False
        if blocked:
            reset = max(reset or 0, blocked)
            # An operator timestamp outranks a cooldown estimate.
            ready = max(blocked, manual or 0)
            estimate = cached.get("source") == "retry_backoff" and not manual and not reported
        self.store.set_meta(f"quota_{provider}", {**cached, "reset_at": reset, "blocked_until": blocked})
        return {"ready": ready, "reset": reset, "estimate": estimate, "error": error}

    def job_ready(self, job, states, now):
        """When a job could next run: the worker's account — the primary's,
        or the configured fallback's while the primary is drained (item
        4b-6) — and at least one of its supervisors' accounts must be usable.
        Also names drained accounts whose reset is only an estimate."""
        account, worker = self.worker_readiness(job, states)
        supervisors = [(spec["provider"], states.get(spec["provider"], {"ready": None, "estimate": False}))
                       for spec in self.allowed(job)]
        best = min((state["ready"] or now) for _, state in supervisors)
        unknown = {account} if worker["ready"] and worker["estimate"] else set()
        if best > now:
            unknown |= {p for p, state in supervisors if state["estimate"]}
        return max(worker["ready"] or now, best), unknown

    def worker_accounts(self, project_root=None):
        """The accounts a worker call may run on (item 4b-6): the effective
        primary worker's own account (item 4a's cooldown key), plus the
        configured worker fallback's when one names a worker runtime — the
        accounts the scheduler must watch and the readiness check accepts.
        `project_root` applies the project's roles like every other reader."""
        worker = effective_roles(self.cfg, project_root=project_root)["worker"]
        accounts = [worker_account(self.cfg, worker["runtime"])]
        fallback = worker.get("fallback")
        if isinstance(fallback, dict) and fallback.get("runtime") in worker_names():
            accounts.append(worker_account(self.cfg, fallback["runtime"]))
        return accounts

    def worker_readiness(self, job, states):
        """(account, state) the job's worker readiness gates on: the primary
        worker's account while it is usable, else the configured fallback's
        (item 4b-6 — a drained primary with a usable fallback does not hold
        the job). When both are drained the EARLIEST window wins (review
        2d263844b623 finding 2: the primary resetting first sends the next
        call back to the primary, so the job wakes then, never at the
        fallback's later reset). Without a fallback the primary's state
        stands."""
        accounts = self.worker_accounts(job.get("repository"))
        primary = states.get(accounts[0], {"ready": None, "estimate": False})
        if not primary.get("ready") or len(accounts) < 2:
            return accounts[0], primary
        fallback = states.get(accounts[1], {"ready": None, "estimate": False})
        if not fallback.get("ready") or fallback["ready"] < primary["ready"]:
            # The fallback is usable now, or resets earlier: the job gates on
            # it (a usable fallback means ready immediately).
            return accounts[1], fallback
        return accounts[0], primary

    def worker_ready(self, job=None):
        """When the worker account this job gates on is usable again, or
        None if it is usable now: the primary's, or — while it is drained —
        the earliest of the primary's and the configured fallback's windows
        (item 4b-6, mirroring worker_readiness over the cooldown reader
        `ready` instead of armed timer states)."""
        ready = [self.ready(account) for account in self.worker_accounts((job or {}).get("repository"))]
        if any(not at for at in ready):
            return None
        return min(ready)

    def arm_timer(self, extra=()):
        """Always invoked before reading any job on every scheduler wake."""
        now = self.clock()
        jobs = [job for job in self.store.jobs() if job["status"] not in HELD]

        def job_worker_accounts(job):
            """This job's worker accounts — none for a job whose project
            configuration cannot be read (review 2d263844b623 finding 1):
            the scheduler keeps running for every other job, and the wake
            loop holds the broken one with the error."""
            try:
                return self.worker_accounts(job.get("repository"))
            except ValueError:
                return []

        # The worker accounts every interested job may run on — the primary's
        # and its configured fallback's (item 4b-6) — beside the supervisors'
        # accounts; a fallback account that no scheduler watches could never
        # be accepted by the readiness checks.
        providers = sorted({*self.providers_in_use(extra), *self.worker_accounts(),
                            *(account for job in jobs for account in job_worker_accounts(job))})
        states = {provider: self.provider_state(provider, now) for provider in providers}
        waiting, unknown = [], set()
        for job in jobs:
            try:
                at, missing = self.job_ready(job, states, now)
            except ValueError:
                continue  # the wake loop holds this job with the error
            if at > now:
                waiting.append(at)
                unknown |= missing
        known = [state["reset"] for state in states.values() if state["reset"]]
        if unknown:
            # A drained account with no reported reset gets a labelled metadata
            # retry, never a fabricated reset.
            kind, when = "quota_discovery_retry", now + self.cfg.quota_retry_seconds
        elif waiting:
            kind, when = "usage_reset", min(waiting)
        elif known:
            kind, when = "usage_poll", min(known)
        else:
            kind, when = "quota_discovery_retry", now + self.cfg.quota_retry_seconds
        if self.timer:
            self.timer.cancel()
        self.wakeup.clear()
        self.timer = threading.Timer(max(0.01, when - now), self.wakeup.set)
        self.timer.daemon = True
        self.timer.start()
        state = {"kind": kind, "at": when, "providers": {p: s["reset"] for p, s in states.items()},
                 "ready": {p: s["ready"] for p, s in states.items() if s["ready"]}, "unknown_reset": sorted(unknown)}
        self.store.set_meta("timer", state)
        self.store.event("timer_armed", kind_detail=kind, at=when, providers=state["providers"],
                         ready=state["ready"], unknown_reset=state["unknown_reset"],
                         lookup_errors={p: s["error"] for p, s in states.items() if s["error"]})
        return state

    # -- intake ------------------------------------------------------------

    def validate_supervisors(self, specs):
        """Greet each chosen model at its chosen effort, so a model or effort the
        account cannot use is refused now rather than after the job is queued."""
        for spec in specs:
            runtime = get_runtime(spec["provider"])
            if getattr(runtime, "gate_before_greeting", False):
                runtime.launch_gate(self.cfg, self.store)
            try:
                self.providers.greet_for_quota(spec["provider"], spec["model"], spec["effort"], self.probe_dir)
            except ProviderError as exc:
                if exc.exhausted:
                    record_exhaustion(self.store, self.cfg, spec["provider"], exc, self.clock())
                elif not exc.transient:
                    message = str(exc)
                    try:
                        detail, _ = json.JSONDecoder().raw_decode(message)
                        if isinstance(detail, list) and detail and isinstance(detail[0], dict):
                            detail = detail[0]  # Codex reports a list of error events
                        if isinstance(detail, dict):
                            message = detail.get("result") or detail.get("message") or detail.get("error") or message
                            if isinstance(message, dict):
                                message = message.get("message") or str(message)
                    except ValueError:
                        pass
                    message = " ".join(str(message).split())[:300]
                    raise ValueError(f"{spec['provider']} model {spec['model'] or 'CLI default'} at effort {spec['effort'] or 'CLI default'} "
                                     f"is not usable: {message}") from exc

    def add(self, objective, folder, supervisor=None, failover="default", pinned=False, plan=None, spec=None):
        folder = Folder(folder)
        # Item 8b: the default supervisor/failover pair is the effective
        # manager role of THIS job's project (identical to the old keys when
        # no roles are set).
        manager, manager_failover = supervisor_specs(self.cfg, project_root=folder.root)
        supervisor = check_supervisor(dict(supervisor or manager), "supervisor", allow_cli_default=True)
        failover = manager_failover if failover == "default" else failover
        if failover:
            check_supervisor(failover, "failover")
            if failover["provider"] == supervisor["provider"]:
                failover = None  # the same account cannot stand in for itself
            elif get_runtime(failover["provider"]).quota_provider == get_runtime(supervisor["provider"]).quota_provider:
                raise ValueError("Supervisor fallback must use a different account")
        owner = self.store.claim(folder.root)
        if owner:
            raise ValueError(f"Job {owner} already works in {folder.root}; wait for it, cancel it or adopt it")
        integrated = self.cfg.integration_mode == "superpowers"
        approved_spec = self.workflow.read_spec(spec) if spec else None
        stages = load_plan(plan, self.cfg.worker_tools, integrated) if plan is not None else []
        if integrated and any(s["role"] not in ("investigate", "implement", "verify") for s in stages):
            raise ValueError("Imported plans cannot assign controller-owned review roles")
        specs = [supervisor] + ([failover] if failover and not pinned else [])
        if not integrated or approved_spec:
            self.validate_supervisors(specs)
        # Receiving a job arms the usage timer before anything else, exactly as a
        # scheduler wake does — greeting this project's effective worker (a
        # scheduler wake has no single folder and greets the global one).
        if not integrated or approved_spec:
            self.refresh_wake_quota(extra=specs, folder=folder.root)
            timer = self.arm_timer(extra=specs)
        else:
            timer = {"kind": "input", "at": None}
        ident = uuid.uuid4().hex[:12]
        job = {"id": ident, "objective": objective, "folder": str(folder.path), "repository": str(folder.root),
               "status": "queued", "phase": "worker" if stages else "plan", "stage_index": 0, "stages": stages,
               "revision": 0, "compact": "", "feedback": "", "supervisor": supervisor, "failover": failover,
               "pinned": pinned, "answered_by": None, "answering": None, "worker_call": None,
               "worker_calls": [], "stage_base": None, "worker_after": None, "report": None, "review": None,
               "write_grants": [], "approval_log": [], "boundary_denials": [], "created_at": self.clock(),
               # Stage 5 Task 1c: this job uses the option-A parity launch. Jobs
               # recorded before the change carry no profile version and keep
               # the old suppressed launch they were pinned to.
               "manager_profile_version": manager_profile.PROFILE_VERSION}
        job.update(workflow=self.cfg.integration_mode, approved_spec=approved_spec)
        if integrated and not approved_spec:
            job.update(status="paused_input", input_kind="design", questions=["Supply an approved specification with answer --spec."],
                       pause_reason="An integrated job requires an approved design before model calls")
        self.store.save(job)
        self.store.set_claim(folder.root, ident)
        self.store.event("job_queued", job_id=ident, objective=objective, folder=job["folder"],
                         supervisor=supervisor, failover=failover, pinned=pinned, planned_stages=len(stages),
                         timer_kind=timer["kind"], timer_at=timer["at"])
        return job

    # -- boundary ----------------------------------------------------------

    def copies(self, job):
        return self.workers.scratch_root.parent / "copies" / job["id"]

    def grants(self, job):
        """Writable paths beyond the folder: the job's copies directory, what the
        user approved for this job, and what they approved for every job."""
        paths = [str(self.copies(job)), *job.get("write_grants", [])]
        for path in self.cfg.standing_grants["paths"]:
            try:
                paths.append(str(check_grant(path, self.store.root)))
            except BoundaryError as exc:
                self.store.event("standing_grant_refused", path=path, error=str(exc))
        return list(dict.fromkeys(paths))

    def boundary(self, job):
        folder = Folder(job["folder"])
        scratch = self.workers.scratch_root / f"job-{job['id']}"
        for path in (scratch, self.copies(job)):
            path.mkdir(parents=True, exist_ok=True)
        hooks, files = folder.protected()
        return Boundary(folder.path, scratch, self.grants(job), [*hooks, *self.workers.runtimes(folder.root)], files,
                        job=job["id"], scratch_root=self.workers.scratch_root)

    # -- optional graph context (stage 3) ---------------------------------

    def graph_store(self):
        """Controller graph storage under this runtime, or None when disabled.

        Graphs live under ``<runtime>/graphs`` and take the runtime ``locks``
        directory — the same one worker calls use — so preparation serializes
        against every other harness call on the repository. Tests may patch
        ``GraphStore`` or override this to inject a fake builder/toolchain.
        """
        from . import graph_bridge
        from .plugins import resolve_plugins
        settings = parse_graphify(resolve_plugins(self.cfg)["graphify"])
        backend = graph_bridge.ensure(self.cfg)
        if backend is None:
            return None
        return GraphStore(self.store.root, settings)

    def prepare_graph(self, job, purpose="plan"):
        """Prepare the job's optional graph context once, before planning.

        Disabled configuration does nothing and leaves no ``graph`` key. A
        ready graph whose binding file still exists is reused, so a restart
        never rebuilds. Any other outcome — including an unavailable
        toolchain, a timeout, a failed build, an empty scope or a busy
        repository — is recorded on the job and reported as a store event,
        and planning proceeds normally: graph context is optional for
        ordinary planning, so nothing here ever pauses the job. The
        repository lock is taken by ``GraphStore.prepare`` itself; the job's
        own Store claim never blocks its own preparation.
        """
        from .plugins import resolve_plugins
        settings = parse_graphify(resolve_plugins(self.cfg, job.get("repository"))["graphify"])
        if not settings.enabled:
            return None
        from . import graph_bridge
        if graph_bridge.ensure(self.cfg, job.get("repository")) is None:
            return None
        graphs = self.graph_store() or GraphStore(self.store.root, settings)
        if graphs is None:
            return None
        recorded = job.get("graph")
        if recorded and recorded.get("status") == "ready" \
                and Path(recorded.get("binding") or "").is_file():
            return recorded  # already holding a usable graph; never rebuild
        try:
            result = graphs.prepare(Folder(job["folder"]))
            binding = str(graphs.write_binding(result)) \
                if result.get("status") == "ready" else None
        except Exception as exc:  # optional context must never hold the job
            result, binding = {"status": "unavailable",
                               "reason": f"{type(exc).__name__}: {exc}"}, None
        record = {"status": result.get("status"), "prepared_for": purpose}
        if binding is not None:
            record.update(binding=binding, graph_id=result["graph_id"],
                          snapshot=result["binding"]["snapshot"],
                          tree=result["binding"]["tree"],
                          scope=result["binding"]["scope"]["relative"],
                          corpus_digest=result["identity"]["corpus_digest"],
                          coverage=result["coverage"])
        else:
            for key in ("reason", "holder", "graph_id"):
                if result.get(key) is not None:
                    record[key] = result[key]
        job["graph"] = record
        self.store.save(job)
        if record["status"] == "ready":
            self.store.event("graph_prepared", job_id=job["id"], purpose=purpose,
                             graph_id=record["graph_id"], binding=binding,
                             snapshot=record["snapshot"], scope=record["scope"],
                             reused=bool(result.get("reused")))
        else:
            self.store.event("graph_unavailable", job_id=job["id"], purpose=purpose,
                             status=record["status"], reason=record.get("reason"))
        return record

    def _graph_payload(self, job, payload):
        """Reference the job's graph context in a decision payload.

        Omitted entirely when graphify is disabled, so legacy payloads stay
        byte-for-byte unchanged. Ready: a compact reference (graph, snapshot,
        scope, coverage, binding) plus the fixed query command and
        instructions — never the graph body or vocabulary. Not ready: the
        status and reason, so the supervisor knows it is unavailable.
        """
        from .plugins import resolve_plugins
        if not parse_graphify(resolve_plugins(self.cfg, job.get("repository"))["graphify"]).enabled:
            return
        recorded = job.get("graph")
        if recorded and recorded.get("status") == "ready":
            binding = recorded["binding"]
            payload["graph"] = {
                "graph_id": recorded["graph_id"],
                "snapshot": recorded["snapshot"],
                "tree": recorded["tree"],
                "scope": recorded["scope"],
                "coverage": recorded["coverage"],
                "binding": binding,
                "query_command": graph_query_command(binding),
                "instructions": GRAPH_QUERY_INSTRUCTIONS,
            }
        elif recorded:
            payload["graph"] = {"status": recorded.get("status"),
                                "reason": recorded.get("reason")}
        else:
            payload["graph"] = {"status": "unavailable",
                                "reason": "no graph was prepared for this job"}

    # -- the manager's decisions -------------------------------------------

    def resolve_manager_launch(self, job, spec):
        """Resolve the headless manager profile before a parity launch (Stage 5
        Task 1c, option A).

        A job that recorded no profile version keeps its pinned suppressed
        launch and resolves nothing (None). Otherwise the profile is resolved
        offline for the launching host; any required integration that is
        missing, or installed hooks the host would not run, raises an
        actionable hold — never launch with a required integration silently
        missing — and the resolved profile's hash is recorded on the job.
        """
        if "manager_profile_version" not in job:
            return None
        profile = manager_profile.resolve_profile(self.cfg, host=spec["provider"], mode="headless",
                                                  folder=Path(job["folder"]))
        holds = manager_profile.hold_reasons(profile)
        if holds:
            raise IntegrationError("Headless manager launch held: " + "; ".join(holds))
        job["manager_profile"] = {"version": profile["profile_version"],
                                  "sha256": manager_profile.profile_hash(profile)}
        # Persisted at once: the job record itself, not only the event, carries
        # the launch configuration's identity even if the call that follows
        # fails or is interrupted.
        self.store.save(job)
        self.store.event("manager_profile_resolved", job_id=job["id"], provider=spec["provider"],
                         sha256=job["manager_profile"]["sha256"])
        return profile

    def consult(self, job, instruction, evidence, schema):
        spec = self.pick(job)
        if spec is None:
            raise ProviderError("Every supervisor account this job may use is drained", exhausted=True)
        job["answering"] = spec
        self.store.save(job)
        boundary = self.boundary(job)
        launch = self.resolve_manager_launch(job, spec)
        # Item 8b: the worker block and the prompt's worker identity follow
        # the effective roles of THIS job's project (the fallback names the
        # drained-account switch, item 4b) — the repository root the job
        # already recorded, not a fresh Folder discovery.
        roles = effective_roles(self.cfg, project_root=job["repository"])
        worker = roles["worker"]
        payload = {"job": {"objective": job["objective"], "compact_handoff": job["compact"],
                           "stage_index": job["stage_index"], "stages": job["stages"], "feedback": job["feedback"]},
                   "evidence": evidence,
                   "worker": {"provider": worker["provider"], "model": worker["model"],
                              "effort": worker["effort"], "fallback": worker["fallback"],
                              "default_runtime": worker["runtime"],
                              "runtimes": worker_runtime_identities(
                                  self.cfg, job["repository"])},
                   "allowed_worker_tools": WORKER_TOOLS, "default_worker_tools": self.cfg.worker_tools,
                   "writable_paths": {"folder": job["folder"], "scratch": str(boundary.scratch),
                                      "copies": str(self.copies(job)), "approved": job.get("write_grants", [])},
                   "approvals": job.get("approval_log", []),
                   "boundary_denials": job.get("boundary_denials", [])[-MAX_DENIALS:]}
        baseline = ""
        if job.get("workflow") == "superpowers":
            baseline, resources = self.integrations.manager_prompt(job["folder"], job["repository"],
                                                                  job.get("manager_integrations"))
            job["manager_integrations"] = resources
            self.store.save(job)
            payload.update(approved_spec=job.get("approved_spec"), user_answers=job.get("input_answers", []))
        self._graph_payload(job, payload)
        answer = self.providers.invoke(spec["provider"], "manager", spec["effort"],
                                       baseline + manager_prompt(roles["worker"]) + instruction
                                       + "\nINPUT DATA:\n" + json.dumps(payload, ensure_ascii=False),
                                       boundary.folder, schema, model=spec["model"], boundary=boundary,
                                       **({"parity": True,
                                           "mcp_servers": [server["name"] for server in launch["mcp_servers"]]}
                                          if launch is not None else {"parity": False}))
        denials = [{"tool": d.get("tool_name"), "input": json.dumps(d.get("tool_input"))[:500]}
                   for d in getattr(self.providers, "last_denials", []) or []]
        if denials:
            job["boundary_denials"] = (job.get("boundary_denials", []) + denials)[-MAX_DENIALS:]
            self.store.event("boundary_denied", job_id=job["id"], provider=spec["provider"], denials=denials)
        decision = validate(loads_lenient(answer), schema)
        job.update(answered_by=spec, answering=None, approval_log=[])
        self.store.event("manager_decided", job_id=job["id"], stage=job["stage_index"] + 1,
                         provider=spec["provider"], model=spec["model"], effort=spec["effort"])
        return decision

    def check_stages(self, job, stages):
        folder = Folder(job["folder"])
        for stage in stages:
            if any(not stage[key].strip() for key in ("title", "task", "acceptance")):
                raise ValueError("Stages require a substantive title, task and acceptance")
            if stage.get("worker_runtime", "pi") not in ("pi", "jcode"):
                raise ValueError('Stage worker_runtime must be "pi" or "jcode"')
            folder.inside(stage["worker_cwd"] or None, self.grants(job))
        if not 1 <= len(job["stages"][:job["stage_index"]]) + len(stages) <= self.cfg.max_stages:
            raise ValueError("Plan exceeds the configured stage limit")

    def request_permissions(self, job, requests):
        """Record what the manager asked for. Unusable requests are refused at
        once, standing grants approved at once; the rest wait for the user."""
        pending = 0
        standing = self.cfg.standing_grants
        for request in requests:
            reason = request["reason"].strip() or "(no reason given)"
            if request["kind"] == "install":
                payload = {"binary": request["binary"].strip(),
                           "package": (request["package"] or request["binary"]).strip()}
                if not BINARY_RE.fullmatch(payload["binary"]) or not PACKAGE_RE.fullmatch(payload["package"]):
                    self.store.add_approval(job["id"], "install", payload, reason, "denied", "unusable name")
                    continue
                if payload["package"] in standing["packages"]:
                    self.store.add_approval(job["id"], "install", payload, reason, "approved", "standing grant")
                    continue
            else:
                try:
                    path = str(check_grant(request["path"].strip(), self.store.root))
                except BoundaryError as exc:
                    self.store.add_approval(job["id"], "write_outside", {"path": request["path"]}, reason,
                                            "denied", str(exc))
                    continue
                payload = {"path": path}
                if path in [str(Path(p).expanduser().resolve()) for p in standing["paths"]]:
                    self.store.add_approval(job["id"], "write_outside", payload, reason, "approved", "standing grant")
                    continue
            self.store.add_approval(job["id"], request["kind"], payload, reason)
            pending += 1
        if pending:
            self.pause(job, "paused_approval", f"Waiting for the user's decision on {pending} request(s); "
                                               "see `approvals`")
        return pending

    def resolve_approvals(self, job):
        """Apply decided requests once none is pending. Returns False while the
        job must keep waiting."""
        if self.store.approvals(job_id=job["id"], status="pending"):
            if job["status"] != "paused_approval":
                self.pause(job, "paused_approval", "Waiting for the user's decision; see `approvals`")
            return False
        for approval in self.store.approvals(job_id=job["id"], applied=0):
            if approval["status"] == "pending":
                continue
            entry = {"id": approval["id"], "kind": approval["kind"], **approval["payload"],
                     "status": approval["status"], "note": approval["note"]}
            self.store.mark_applied(approval["id"])
            if approval["status"] == "approved" and approval["kind"] == "install":
                payload = approval["payload"]
                try:
                    result = install_tool(self.cfg, self.store, payload["binary"], payload["package"])
                except ValueError as exc:
                    result = {"installed": False, "output": str(exc)}
                entry["installed"] = result["installed"]
                if not result["installed"]:
                    job.setdefault("approval_log", []).append(entry)
                    self.pause(job, "paused_tools", f"Approved install of {payload['package']} did not provide "
                                                    f"{payload['binary']}; install it manually, then `retry`")
                    return False
            if approval["status"] == "approved" and approval["kind"] == "write_outside":
                job["write_grants"] = list(dict.fromkeys([*job.get("write_grants", []), approval["payload"]["path"]]))
            job.setdefault("approval_log", []).append(entry)
        if job["status"] == "paused_approval":
            job["status"] = "queued"
            self.store.event("job_resumed", job_id=job["id"], previous_status="paused_approval")
        self.store.save(job)
        return True

    # -- phases ------------------------------------------------------------

    def plan(self, job):
        self.prepare_graph(job, "plan")
        files = Folder(job["folder"]).files()
        decision = self.consult(job, PLAN_INSTRUCTION, {"repository_files": files[:24000],
                                                        "listing_truncated": len(files) > 24000}, PLAN_SCHEMA)
        self.check_stages(job, decision["stages"])
        job.update(stages=decision["stages"], phase="worker")
        self.store.save(job)
        self.store.event("job_allocated", job_id=job["id"], stages=decision["stages"])
        self.request_permissions(job, decision["permission_requests"])
        return True

    def stage_payload(self, job, stage):
        context = [f"Overall objective: {job['objective']}"]
        if job["compact"]:
            context.append("Handoff from earlier stages:\n" + job["compact"])
        if job["feedback"]:
            context.append("Manager feedback on the previous attempt:\n" + job["feedback"])
        payload = {"title": stage["title"], "task": stage["task"], "acceptance": stage["acceptance"],
                   "context": "\n\n".join(context)}
        # Controller-run stage checks (Task 1) reach the worker call whenever the
        # stage names any; an empty list means none, exactly as in worker.check_stage.
        if stage.get("checks"):
            payload["checks"] = list(stage["checks"])
        return payload

    def dispatch(self, job):
        stage = job["stages"][job["stage_index"]]
        requires = [f"{entry['binary']}:{entry['package']}" for entry in stage["required_tools"]]
        # Executables the user approved for every job are installed without asking.
        for entry in stage["required_tools"]:
            if not shutil.which(entry["binary"]) and entry["package"] in self.cfg.standing_grants["packages"]:
                install_tool(self.cfg, self.store, entry["binary"], entry["package"])
        # The call's base continues the job's latest snapshot, so a file an ignore rule
        # hid along the way never reads as deleted.
        result = self.workers.start(job["folder"], self.stage_payload(job, stage), stage["worker_tools"], requires,
                                    stage["worker_cwd"] or None, self.grants(job), job=job["id"],
                                    since=job.get("reviewed"), runtime=stage.get("worker_runtime"),
                                    **({"mode": "legacy"} if self.cfg.integration_mode != "legacy" else {}))
        status = result["status"]
        if status == "started":
            job["worker_call"] = result["call_id"]
            job["worker_calls"].append(result["call_id"])
            job["stage_base"] = job.get("stage_base") or result["base"]
            self.store.save(job)
            self.store.event("worker_dispatched", job_id=job["id"], stage=job["stage_index"] + 1,
                             call_id=result["call_id"], revision=job["revision"])
            return True
        if status == "needs_install":
            self.request_permissions(job, [{"kind": "install", "binary": m["binary"], "package": m["package"],
                                            "path": "", "reason": f"Stage '{stage['title']}' requires it"}
                                           for m in result["missing"]])
            return True
        if status == "worker_drained":
            self.pause(job, "paused_usage", "Worker usage exhausted", "zai", result["reset_at"])
            return False
        if status == "needs_setup":
            self.pause(job, "paused_config",
                       result.get("reason", "Worker runtime setup required") +
                       (f"; {result['next']}" if result.get("next") else ""))
            return False
        self.pause(job, "paused_transient", f"Repository busy: {result.get('holder')}",
                   reset_at=self.clock() + 60)
        return False

    def collect(self, job, status):
        """Turn a finished worker call into the next step of the job."""
        job["worker_call"] = None
        failure = status.get("failure") or {}
        if status["state"] == "finished":
            job.update(report=status.get("report"), worker_after=status.get("after"), phase="review")
            self.store.save(job)
            return True
        self.store.save(job)
        if failure.get("kind") == "exhausted":
            self.pause(job, "paused_usage", failure.get("message", "Worker usage exhausted"), "zai",
                       failure.get("reset_at"))
            return False
        if failure.get("kind") in ("transient", "lost"):
            raise ProviderError(f"Worker call {status['call_id']}: {failure.get('message')}", transient=True)
        if status["state"] == "stopped":
            self.pause(job, "paused_manual", f"Worker call {status['call_id']} was stopped")
            return False
        self.pause(job, "paused_error", f"Worker call {status['call_id']} failed: {failure.get('message')}")
        return False

    def review(self, job):
        folder = Folder(job["folder"])
        diff = folder.diff(job["stage_base"], job["worker_after"])
        call = job["worker_calls"][-1]
        evidence = {"report": job["report"], "diff": diff[:DIFF_REVIEW_LIMIT],
                    "diff_truncated": len(diff) > DIFF_REVIEW_LIMIT, "worker_call": call,
                    "ignore_changes": folder.ignore_changes(job["stage_base"], job["worker_after"]),
                    "worker_trace_tail": self.workers.trace(self.workers.calls / call, TRACE_LINES)}
        decision = self.consult(job, REVIEW_INSTRUCTION, evidence, REVIEW_SCHEMA)
        # The manager may have edited the folder itself; that is part of the stage.
        scratch = self.workers.scratch_root / f"job-{job['id']}"
        reviewed = folder.snapshot(f"{REF_PREFIX}/{job['id']}/stage-{job['stage_index'] + 1:03}-r{job['revision']}",
                                   f"trypulacion {job['id']} reviewed", scratch, since=job["worker_after"])
        edited = folder.tree(reviewed) != folder.tree(job["worker_after"])
        job.update(review=decision, reviewed=reviewed, supervisor_edited=edited)
        self.store.event("stage_examined", job_id=job["id"], stage=job["stage_index"] + 1, decision=decision,
                         supervisor_edited=edited)
        verdict = decision["verdict"]
        if verdict == "approve" and (not decision["handoff"].strip() or len(diff) > DIFF_REVIEW_LIMIT):
            verdict, decision["feedback"] = "revise", ("Acceptance gate: missing handoff or oversized unreviewed "
                                                       "diff. " + decision["feedback"])
        stage = job["stages"][job["stage_index"]]
        if verdict == "approve":
            job["phase"] = "accept"
        elif verdict == "replan":
            if not decision["remaining_stages"]:
                raise ValueError("A replan needs at least one remaining stage")
            self.check_stages(job, decision["remaining_stages"])
            job.update(stages=job["stages"][:job["stage_index"]] + decision["remaining_stages"], revision=0,
                       feedback=decision["feedback"], phase="worker", stage_base=None)
        else:
            stage.update(worker_tools=decision["worker_tools"], required_tools=decision["required_tools"],
                         worker_cwd=decision["worker_cwd"])
            self.check_stages(job, [stage])
            job.update(revision=job["revision"] + 1, feedback=decision["feedback"], phase="worker")
        self.store.save(job)
        if job["phase"] == "worker" and verdict == "revise" and job["revision"] >= self.cfg.max_revisions:
            self.pause(job, "paused_review", "Revision limit reached; inspect the manager's feedback")
        self.request_permissions(job, decision["permission_requests"])
        return True

    def accept(self, job):
        index = job["stage_index"]
        folder = Folder(job["folder"])
        archive = {"stage": job["stages"][index], "report": job["report"], "review": job["review"],
                   "worker_calls": job["worker_calls"], "base": job["stage_base"], "accepted": job["reviewed"],
                   "supervisor_edited": job.get("supervisor_edited"), "answered_by": job["answered_by"],
                   # Graph references only (stage 5): the calls' bindings plus the
                   # job-level planning graph; [] when none, so old readers work.
                   "graphs": self.workers.graph_refs(job["worker_calls"])}
        if job.get("graph"):
            archive["job_graph"] = job["graph"]
        dest = self.store.root / "stages" / job["id"]
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"{index + 1:03}.json").write_text(json.dumps(archive, indent=2) + "\n")
        folder.set_ref(f"{REF_PREFIX}/{job['id']}/stage-{index + 1:03}", job["reviewed"])
        # The accepted handoff replaces detailed history as the job's memory.
        job.update(compact=job["review"]["handoff"], stage_index=index + 1, phase="worker", revision=0,
                   report=None, review=None, feedback="", stage_base=None, worker_after=None, worker_calls=[],
                   transient_attempts=0)
        if job["stage_index"] == len(job["stages"]):
            job["status"] = "completed"
            self.store.set_claim(job["repository"], None)
        self.store.save(job)
        self.store.event("stage_accepted", job_id=job["id"], stage=index + 1, archive=str(dest / f"{index + 1:03}.json"))
        seq = controller_event(self.store, "stage_accepted", subject=f"{job['id']}:{index + 1}",
                                job_id=job["id"],
                                payload={"job_id": job["id"], "stage": index + 1,
                                         "stages": len(job["stages"])})
        self.enqueue_stage_refresh(job, index, seq)
        if job["status"] == "completed":
            self.store.event("job_completed", job_id=job["id"], folder=job["folder"])
            self.docs_commit(job)
        return True

    def docs_commit(self, job):
        """Commit the project's working documents now the job is complete.

        The same `docs commit` the CLI offers, run for the job's folder with
        the job id (item 2). Best-effort by contract: the outcome becomes a
        job event, and a failure is logged without ever failing or reopening
        the completed job."""
        try:
            result = commit_docs(job["folder"], job_id=job["id"])
            self.store.event("docs_committed", job_id=job["id"], committed=result["committed"],
                             path=result["path"], reason=result.get("reason"))
        except Exception as exc:  # documents never fail a finished job
            try:
                self.store.event("docs_commit_failed", job_id=job["id"], error=str(exc))
            except Exception:
                pass
        return None

    def enqueue_stage_refresh(self, job, index, seq):
        """Queue the accepted stage's Graphify refresh (Task 7a).

        Runs only when graphify is enabled, the runtime holds an enrolled
        session for exactly this repository's worktree and the acceptance
        event landed on it (``seq``); otherwise there is nothing to refresh.
        The refresh is best-effort context: a refused or failed enqueue
        becomes a visible store event and NEVER fails the acceptance — the
        export is taken under the queue's own brief repository lock."""
        if seq is None:
            return None
        try:
            from .plugins import resolve_plugins
            if not parse_graphify(resolve_plugins(self.cfg, job.get("repository"))["graphify"]).enabled:
                return None
            from . import graph_bridge
            if graph_bridge.ensure(self.cfg, job.get("repository")) is None:
                return None
            from .context import ContextStore
            from .folder import Folder as _Folder
            from .maintenance import MaintenanceQueue
            session = ContextStore(self.store).current_session()
            if session is None:
                return None
            worktree = session.get("worktree")
            if not isinstance(worktree, str) or not worktree.strip():
                return None
            root = str(_Folder(job["folder"]).root)
            if os.path.realpath(worktree) != os.path.realpath(root):
                return None  # the enrolled session belongs to another checkout
            if self._maintenance_queue is None:
                self._maintenance_queue = MaintenanceQueue(self.cfg, self.store)
            result = self._maintenance_queue.enqueue_stage(
                session["session_id"], f"{job['id']}:{index + 1}", job["reviewed"], seq)
            if isinstance(result, dict) and result.get("task_id"):
                self.store.event("graph_refresh_queued", job_id=job["id"],
                                 stage=index + 1, task_id=result["task_id"],
                                 snapshot=job["reviewed"],
                                 deduplicated=bool(result.get("deduplicated")))
            else:
                self.store.event("graph_refresh_enqueue_failed", job_id=job["id"],
                                 stage=index + 1,
                                 status=(result or {}).get("status"),
                                 reason=(result or {}).get("reason"))
            return result
        except Exception as exc:  # optional context must never fail acceptance
            try:
                self.store.event("graph_refresh_enqueue_failed", job_id=job["id"],
                                 stage=index + 1, error=str(exc))
            except Exception:
                pass
            return None

    def advance(self, job):
        if job.get("workflow") == "superpowers":
            return self.workflow.advance(job)
        phase = job["phase"]
        if phase == "plan":
            return self.plan(job)
        if phase == "worker":
            if job.get("worker_call"):
                status = self.workers.status(job["worker_call"])
                return False if status["state"] in ACTIVE else self.collect(job, status)
            return self.dispatch(job)
        if phase == "review":
            return self.review(job)
        if phase == "accept":
            return self.accept(job)
        raise ValueError(f"Unknown phase {phase}")

    def answer(self, job_id, text="", spec=None):
        return self.workflow.answer(job_id, text, spec)

    # -- control -----------------------------------------------------------

    def notify(self, job, status, reason):
        if not self.cfg.notify_command:
            return
        try:
            subprocess.Popen([*self.cfg.notify_command, f"trypulacion: job {job['id']} {status}: {reason}"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as exc:
            self.store.event("notify_failed", job_id=job["id"], error=str(exc))

    def pause(self, job, status, reason, provider=None, reset_at=None):
        job.update(status=status, pause_reason=reason, paused_provider=provider, resume_at=reset_at)
        self.store.save(job)
        self.store.event("job_paused", job_id=job["id"], status=status, provider=provider,
                         resume_at=reset_at, reason=reason)
        controller_event(self.store, "pause", subject=job["id"], job_id=job["id"],
                         payload={"job_id": job["id"], "status": status,
                                  "reason": short(reason), "resume_at": reset_at})
        if status in NOTIFY:
            self.notify(job, status, reason)

    def apply_controls(self):
        """Operator requests, applied between scheduler steps."""
        for job in self.store.jobs():
            control = self.store.meta(f"control_{job['id']}")
            if not control:
                continue
            self.store.set_meta(f"control_{job['id']}", None)
            action = control if isinstance(control, str) else control["action"]
            if job["status"] in ("completed", "cancelled"):
                self.store.event("job_control_ignored", job_id=job["id"], action=action, status=job["status"])
                continue
            if action == "pause":
                self.pause(job, "paused_manual", "Operator paused the job")
            elif action == "retry":
                if job.get("questions") and job.get("workflow") == "superpowers":
                    self.pause(job, "paused_input", "Use answer to supply the requested user input")
                else:
                    job.update(status="queued", revision=0, transient_attempts=0)
            elif action == "cancel":
                if job.get("worker_call"):
                    self.workers.stop(job["worker_call"])
                job["status"] = "cancelled"
                self.store.set_claim(job["repository"], None)
            elif action == "adopt":
                # An interactive session takes over; the repository is free for it.
                job["status"] = "adopted"
                self.store.set_claim(job["repository"], None)
            elif action == "release":
                owner = self.store.claim(job["repository"])
                if owner and owner != job["id"]:
                    self.store.event("job_release_refused", job_id=job["id"], owner=owner)
                    continue
                self.store.set_claim(job["repository"], job["id"])
                job["status"] = "queued"
            elif action == "switch":
                job["supervisor"] = control["supervisor"]
                if (job.get("failover") and
                        get_runtime(job["failover"]["provider"]).quota_provider ==
                        get_runtime(job["supervisor"]["provider"]).quota_provider):
                    job["failover"] = None
            self.store.save(job)
            self.store.event("job_control_applied", job_id=job["id"], action=action)

    # -- scheduling --------------------------------------------------------

    def busy(self):
        """Whether a worker call of an active job is still running."""
        for job in self.store.jobs():
            if job["status"] not in HELD and job.get("worker_call"):
                if self.workers.status(job["worker_call"])["state"] in ACTIVE:
                    return True
        return False

    def wake(self, refresh_quota=True):
        if refresh_quota:
            self.refresh_wake_quota()
        timer = self.arm_timer()
        # The FIRST job operation after arming the timer is the status inspection.
        jobs = self.store.jobs()
        self.store.event("job_status_checked", jobs=[{"id": j["id"], "status": j["status"], "phase": j["phase"]}
                                                     for j in jobs])
        active = self.store.meta("active_process")
        if active:
            try:
                os.kill(active["pid"], 0)
            except ProcessLookupError:
                self.store.set_meta("active_process", None)
            else:
                raise LiveProcessBusy(f"Previous model process {active['pid']} is still alive; refusing concurrent recovery")
        self.apply_controls()
        now = self.clock()
        runnable = []
        for job in self.store.jobs():
            if job["status"] in HELD or not self.resolve_approvals(job):
                continue
            if job["status"] == "paused_transient" and (job.get("resume_at") or 0) > now:
                continue
            calling = job.get("worker_call") and self.workers.status(job["worker_call"])["state"] in ACTIVE
            if job["phase"] != "accept" and not calling:
                # Accepting is local bookkeeping and a running worker call has
                # already passed the gate; everything else needs usable
                # accounts. Item 4b-6: the worker readiness accepts the
                # configured fallback while the primary account is drained,
                # exactly as the start switch and job_ready do. A project
                # configuration this job's repository can no longer read holds
                # THIS job alone with the error (review 2d263844b623 finding
                # 1); the loop continues for every other job.
                try:
                    worker = self.worker_ready(job)
                except ValueError as exc:
                    self.pause(job, "paused_config", str(exc))
                    continue
                supervisor = min((self.ready(spec["provider"]) or now) for spec in self.allowed(job))
                if worker or supervisor > now:
                    drained = [p for p in [*self.worker_accounts(job.get("repository")),
                                           *(s["provider"] for s in self.allowed(job))]
                               if self.ready(p)]
                    unknown = set(drained) & set(timer["unknown_reset"])
                    self.pause(job, "paused_reset_unknown" if unknown else "paused_usage",
                               f"{', '.join(drained)} usage exhausted; waiting for the account to reset",
                               drained[0] if drained else None, max(worker or now, supervisor))
                    continue
            if job["status"] != "running":
                self.store.event("job_resumed", job_id=job["id"], previous_status=job["status"])
                job["status"] = "running"
                self.store.save(job)
            runnable.append(job)
        progressed = False
        for job in runnable:
            try:
                progressed = self.advance(job) or progressed
            except ProviderError as exc:
                spec = job.get("answering")
                if exc.exhausted:
                    if spec:
                        record_exhaustion(self.store, self.cfg, spec["provider"], exc, self.clock())
                    job["answering"] = None
                    self.store.save(job)
                    # With a failover account usable, the next wake continues there.
                    progressed = True
                elif exc.transient and job.get("transient_attempts", 0) < TRANSIENT_MAX_ATTEMPTS:
                    job["transient_attempts"] = job.get("transient_attempts", 0) + 1
                    backoff = min(60 * 2 ** (job["transient_attempts"] - 1), 900)
                    self.pause(job, "paused_transient", f"Transient failure (attempt {job['transient_attempts']}"
                                                        f"/{TRANSIENT_MAX_ATTEMPTS}); retrying: {exc}",
                               reset_at=self.clock() + backoff)
                else:
                    self.pause(job, "paused_error", str(exc))
            except IntegrationError as exc:
                self.pause(job, "paused_config", str(exc))
            except (ValueError, RuntimeError, OSError) as exc:
                self.pause(job, "paused_error", str(exc))
        return progressed

    def wake_or_defer(self, refresh_quota, watch):
        # A process recorded by another command (for example a submit's greeting)
        # may still be running. A watcher waits for it instead of exiting.
        try:
            return self.wake(refresh_quota=refresh_quota)
        except LiveProcessBusy as exc:
            if not watch:
                raise
            self.store.event("wake_deferred", reason=str(exc))
            return False

    def run(self, watch=False):
        def stop(signum, frame):
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGTERM, stop)
        try:
            with self.store.lock():
                refresh_quota = True
                while True:
                    if not refresh_quota:
                        timer = self.store.meta("timer", {})
                        refresh_quota = self.clock() >= timer.get("at", float("inf"))
                    progressed = self.wake_or_defer(refresh_quota, watch)
                    refresh_quota = False
                    if progressed:
                        continue
                    busy = self.busy()
                    if not watch and not busy:
                        return
                    # Poll a running worker call often; otherwise wake for timers,
                    # OS sleep, clock changes and operator updates.
                    signaled = self.wakeup.wait(timeout=5 if busy else min(60, self.cfg.quota_retry_seconds))
                    timer = self.store.meta("timer", {})
                    refresh_quota = signaled or self.clock() >= timer.get("at", float("inf"))
        finally:
            signal.signal(signal.SIGTERM, previous)
            if self.timer:
                self.timer.cancel()
