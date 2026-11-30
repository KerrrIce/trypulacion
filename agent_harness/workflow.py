"""Superpowers task/review phases, using the existing durable call/approval engine."""
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path

from .config import effective_roles, review_backend_of
from .contract import (OUTER_HOST_EVIDENCE, PLAN_INSTRUCTION, PLAN_V2_SCHEMA, REVIEW_INSTRUCTION,
                       REVIEW_V2_SCHEMA, read_review_result, validate_role_report)
from .context import controller_event
from .engine import graph_query_command
from .folder import Folder, REF_PREFIX
from .gate import fallback_identity, worker_blocked_until
from .integrations import IntegrationError, REVIEW_TOOLS
from .worker import (ACTIVE, EXECUTION_EVIDENCE_NOTE, WorkerCalls, execution_evidence_entry)

REVIEW_LIMIT = 400000
#: A review-package ident must name one file inside the controller's package
#: directory: a single token of alphanumerics and . _ - that starts with an
#: alphanumeric, so no path separator, parent step or hidden escape — and no
#: untrusted package field — can steer where the patch is written.
PACKAGE_IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def write_review_package(directory, ident, package):
    """Write one review evidence package and its plain-text patch sibling
    (recovery Task 2), and return the package's path.

    Both review paths share this writer, so a read-only reviewer always finds
    the same layout: ``<ident>.json`` holds the controller-built metadata with
    a controller-generated ``diff_path`` placed before the large inline
    ``diff`` (kept for compatibility), and the sibling ``<ident>.patch`` holds
    exactly that diff as plain text, so hunks survive any single-line output
    limit. The patch path is derived only from the controller's own directory
    and ident — never from package fields — and an unsafe ident, a symlinked
    target, a missing diff or one over the evidence limit is refused outright
    rather than written somewhere else or truncated. An empty diff is allowed:
    a stage that changed nothing is reviewed with exactly that evidence."""
    if not isinstance(ident, str) or not PACKAGE_IDENT_RE.fullmatch(ident):
        raise ValueError(f"Unsafe review package ident: {ident!r}")
    diff = package.get("diff") if isinstance(package, dict) else None
    if not isinstance(diff, str):
        raise ValueError("A review package needs the controller's diff as a string")
    if len(diff) > REVIEW_LIMIT:
        raise ValueError("Review diff exceeds the evidence limit; split the task")
    directory = Path(directory)
    root = directory.resolve()
    targets = {suffix: directory / f"{ident}{suffix}" for suffix in (".json", ".patch")}
    for target in targets.values():
        if target.is_symlink():
            raise ValueError(f"Refusing a symlinked review package path: {target}")
        resolved = target.resolve()
        if resolved.parent != root or resolved.name != target.name:
            raise ValueError(f"Review package path escapes its directory: {target}")
    directory.mkdir(parents=True, exist_ok=True)
    file, patch = targets[".json"], targets[".patch"]
    ordered = {key: value for key, value in package.items() if key not in ("diff", "diff_path")}
    ordered["diff_path"] = str(patch)   # controller-chosen; an incoming field never survives
    ordered["diff"] = diff
    patch.write_text(diff, encoding="utf-8")
    file.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return file


class SuperpowersWorkflow:
    def __init__(self, engine):
        self.e = engine

    @staticmethod
    def read_spec(path):
        file = Path(path).expanduser().resolve()
        raw = file.read_bytes()
        if not raw.strip() or len(raw) > 128000:
            raise ValueError("Approved specification must be non-empty and at most 128000 bytes")
        return {"path": str(file), "text": raw.decode("utf-8"), "sha256": hashlib.sha256(raw).hexdigest()}

    def save(self, job):
        self.e.store.save(job)

    def hold_input(self, job, questions, kind="context"):
        job.update(questions=questions, input_kind=kind)
        self.e.pause(job, "paused_input", "User input required: " + "; ".join(questions))
        return False

    def answer(self, ident, text="", spec=None):
        if os.environ.get("AGENT_MANAGER_JOB"):
            raise ValueError("Only the user may answer a held job or approve its specification")
        job = self.e.store.get(ident)
        if job["status"] != "paused_input":
            raise ValueError("Job is not waiting for user input")
        if job.get("input_kind") == "design" and not spec:
            raise ValueError("Supply --spec to identify an approved design")
        if spec:
            job["approved_spec"] = self.read_spec(spec)
        if not text.strip() and not spec:
            raise ValueError("An answer must contain text or an approved specification")
        job.setdefault("input_answers", []).append({"questions": job.get("questions", []), "answer": text,
                                                   "spec": job.get("approved_spec", {}).get("sha256")})
        job.update(status="queued", questions=[], feedback=text or job.get("feedback", ""))
        self.save(job)
        self.e.store.event("job_input_answered", job_id=ident, input_kind=job.get("input_kind"))
        return job

    def plan(self, job):
        self.e.prepare_graph(job, "plan")
        decision = self.e.consult(job, PLAN_INSTRUCTION +
            "\nUse only investigate, implement, or verify plan roles. The controller creates fresh reviewers. "
            "Choose worker skills from the project catalogue; native child agents are disabled. "
            "Set needs_input and concrete questions if required decisions are missing.\n",
            {"repository_files": Folder(job["folder"]).files()[:24000],
             "worker_catalogue": self.e.integrations.task_catalogue(job["folder"], job["repository"])[0]}, PLAN_V2_SCHEMA)
        if decision["needs_input"]:
            if not decision["questions"]:
                raise ValueError("A needs_input plan must contain questions")
            return self.hold_input(job, decision["questions"])
        if not decision["stages"]:
            raise ValueError("An implementation plan cannot be empty")
        if any(stage["role"] not in ("implement", "investigate", "verify") for stage in decision["stages"]):
            raise ValueError("The controller, not planned tasks, owns independent review roles")
        self.e.check_stages(job, decision["stages"])
        job.update(stages=decision["stages"], phase="worker")
        self.save(job)
        self.e.request_permissions(job, decision["permission_requests"])
        return True

    def payload(self, job, stage):
        specification = job["approved_spec"]
        file = self.e.store.root / "specifications" / (specification["sha256"] + ".md")
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.exists() and file.read_text() != specification["text"]:
            raise IntegrationError("Pinned approved specification changed")
        file.write_text(specification["text"])
        payload = self.e.stage_payload(job, stage)
        payload["context"] += "\nRead the approved specification: " + str(file)
        return {**payload, "role": stage.get("role", "implement"), "skills": stage.get("skills", [])}

    def started(self, job, result):
        if result["status"] == "started":
            job["worker_call"] = result["call_id"]
            job.setdefault("worker_calls", []).append(result["call_id"])
            job["job_base"] = job.get("job_base") or result["base"]
            self.save(job)
            return True
        if result["status"] == "needs_setup":
            # Q2 (2026-11-05): the memory store is granted automatically by
            # start, so a setup refusal is configuration the manager must
            # fix — never a permission request. There is no memory approval.
            self.e.pause(job, "paused_config", result.get("reason", "Integration setup required"))
            return False
        if result["status"] == "needs_install":
            self.e.request_permissions(job, [{"kind": "install", "binary": m["binary"], "package": m["package"],
                "path": "", "reason": "Required executable is missing"} for m in result["missing"]])
            return False
        if result["status"] == "worker_drained":
            self.e.pause(job, "paused_usage", "Worker usage exhausted", "zai", result["reset_at"])
            return False
        self.e.pause(job, "paused_transient", "Repository busy", reset_at=self.e.clock() + 60)
        return False

    def dispatch(self, job, final_fix=False):
        stage = job["final_fix_stage"] if final_fix else job["stages"][job["stage_index"]]
        payload = self.payload(job, stage)
        requires = [f"{r['binary']}:{r['package']}" for r in stage["required_tools"]]
        tools = list(dict.fromkeys([*stage["worker_tools"], "read"]))
        if job.get("resume_call"):
            result = self.e.workers.resume(job["resume_call"], job.get("feedback", ""), job=job["id"],
                stage=payload, tools=tools, grants=self.e.grants(job), requires=requires,
                cwd=stage["worker_cwd"] or None)
        else:
            result = self.e.workers.start(job["folder"], payload, tools, requires,
                stage["worker_cwd"] or None, self.e.grants(job), job=job["id"],
                since=job.get("reviewed"), mode="superpowers",
                runtime=stage.get("worker_runtime"))
        if self.started(job, result):
            job["stage_base"] = job.get("stage_base") or result["base"]
            job["implementer_call"] = result["call_id"]
            job.pop("resume_call", None)
            self.save(job)
            return True
        return False

    def collect_implementation(self, job, status, final_fix=False):
        if status["state"] != "finished":
            if (status.get("failure") or {}).get("kind") == "setup":
                job["worker_call"] = None
                self.e.pause(job, "paused_config", status["failure"]["message"])
                return False
            if (status.get("failure") or {}).get("kind") != "exhausted" \
                    and WorkerCalls.report_repair_exhausted(status):
                # Recovery Task 1: the call's one report repair was attempted
                # and never produced a valid report. An interrupted or failed
                # repair is never retried, never continued as implementation
                # and never answered with a fresh dispatch: the manager must
                # decide (a quota hold keeps its own distinct pause below).
                job["worker_call"] = None
                job.pop("resume_call", None)
                if status["state"] == "stopped" or (status.get("failure") or {}).get("kind") == "stopped":
                    self.e.pause(job, "paused_manual", f"Worker call {status['call_id']} was stopped "
                                 "during its report repair; manager intervention required")
                else:
                    self.e.pause(job, "paused_error", f"Worker call {status['call_id']} ended "
                                 f"{status['state']} after its one report repair: "
                                 + ((status.get("failure") or {}).get("message")
                                    or "the corrected report is unusable")
                                 + "; manager intervention required")
                return False
            call = job["worker_call"]
            if status.get("session"):
                job["resume_call"] = call
            return self.e.collect(job, status)
        stage = job["final_fix_stage"] if final_fix else job["stages"][job["stage_index"]]
        report = validate_role_report(status["report"], stage.get("role", "implement"))
        job.update(worker_call=None, worker_after=status["after"], snapshot_tip=status["after"], report=status["report"])
        job["last_assignment_skills"] = list(stage.get("skills", []))
        if report["status"] == "needs_context":
            job["resume_call"] = job["implementer_call"]
            self.save(job)
            return self.hold_input(job, report["questions"])
        if not report["complete"]:
            self.e.pause(job, "paused_review", report["summary"])
            return False
        # Controller-run checks (Task 1/4): recorded for the reviewer and the
        # manager, and a failed run goes straight back to the same worker
        # conversation while the auto-fix budget lasts — no manager consult.
        # When the budget is used up, the task review continues as today, so
        # the reviewer and then the manager see the failing checks. A final
        # correction wave is never auto-fixed: stage_index == len(stages), so
        # the ordinary worker loop cannot run; its failed checks stay recorded
        # for the manager's final review (the one-wave rule, harness_issues/020).
        job["harness_checks"] = status.get("harness_checks")
        if (not final_fix and status.get("checks_passed") is False and
                job.get("auto_fixes", 0) < self.e.cfg.auto_fix_rounds):
            from .loops import checks_note
            return self.auto_fix(job, "checks", checks_note(status.get("harness_checks")))
        job["phase"] = "final_review" if final_fix else "task_review"
        self.save(job)
        return True

    def snapshot(self, job, label):
        scratch = self.e.workers.scratch_root / f"job-{job['id']}"
        snapshot = Folder(job["folder"]).snapshot(None, label, scratch,
            since=job.get("snapshot_tip") or job.get("reviewed") or job.get("worker_after"))
        job["snapshot_tip"] = snapshot
        return snapshot

    def evidence_call_ids(self, job, final):
        """The implementation call ids a review's evidence covers (recovery
        Task 2): the current stage's worker calls, plus every archived stage's
        for a cumulative final review. Reviewer calls are tracked separately
        in `review_calls` and excluded — only implementation work carries
        check evidence."""
        ids, reviewers = [], set()
        if final:
            for path in sorted((self.e.store.root / "stages" / job["id"]).glob("*.json")):
                try:
                    archive = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                ids += [call for call in archive.get("worker_calls") or [] if isinstance(call, str)]
                reviewers.update(call for call in archive.get("review_calls") or [] if isinstance(call, str))
        ids += [call for call in job.get("worker_calls") or [] if isinstance(call, str)]
        reviewers.update(call for call in job.get("review_calls") or [] if isinstance(call, str))
        return [call for call in dict.fromkeys(ids) if call not in reviewers]

    def execution_evidence(self, job, folder, head, final):
        """The controller-run check evidence for a review package (recovery
        Task 2): one entry per implementation call the reviewed work covers,
        oldest first — the current stage's calls, plus every archived stage's
        for a cumulative final review, which must not pretend the last call's
        checks prove earlier stages' trees. Each entry keeps the call's actual
        results and provenance; only a provenance tree equal to the reviewed
        candidate's tree counts as applying to it."""
        try:
            head_tree = folder.tree(head)
        except (RuntimeError, OSError):
            head_tree = None
        entries = []
        for call_id in self.evidence_call_ids(job, final):
            try:
                _, _, status = self.e.workers.read(call_id)
            except (ValueError, OSError, KeyError, json.JSONDecodeError):
                continue
            entries.append(execution_evidence_entry(call_id, status, head_tree))
        return entries

    def dispatch_review(self, job, final=False):
        folder = Folder(job["folder"])
        if "review_backend" not in job:
            # Task 8b: each new review reads the configured backend once, at
            # creation, and records it on the job; retried and repaired
            # reviews of the same attempt keep the recorded value. Item 8b:
            # "configured" is the effective reviewer (the project file included).
            job["review_backend"] = review_backend_of(self.e.cfg, project_root=folder.root)
        base = job["job_base"] if final else job["stage_base"]
        head = (job["review_candidate"] if "review_retry_integrations" in job and job.get("review_candidate")
                else self.snapshot(job, "Review candidate"))
        diff = folder.diff(base, head)
        if len(diff) > REVIEW_LIMIT:
            self.e.pause(job, "paused_review", "Review diff exceeds the evidence limit; split the task")
            return False
        stage = {"title": "Final cumulative review", "skills": job.get("last_assignment_skills", [])} if final else job["stages"][job["stage_index"]]
        package = {"folder": str(folder.path), "base": base, "head": head,
                   "approved_spec": job["approved_spec"], "task": stage,
                   "user_answers": job.get("input_answers", []),
                   "diff": diff, "implementer_report": job.get("report"),
                   "implementer_call": job.get("implementer_call"),
                   "worker_trace_tail": self.e.workers.trace(self.e.workers.calls / job["implementer_call"], 40),
                   "handoff": job.get("compact", ""), "ignore_changes": folder.ignore_changes(base, head),
                   # The controller's own check results (Task 4), with the
                   # standing instruction that weakening them is a finding.
                   "harness_checks": job.get("harness_checks"),
                   # Recovery Task 2: the same results as provenance-carrying
                   # entries, so a reviewer can see which tree each batch
                   # actually ran against — including every earlier stage of a
                   # cumulative final review.
                   "execution_evidence": self.execution_evidence(job, folder, head, final),
                   "execution_evidence_note": EXECUTION_EVIDENCE_NOTE,
                   "check_edit_warning": "Treat edits that weaken tests or the stage checks as findings."}
        directory = self.e.store.root / "review-packages" / job["id"]
        file = write_review_package(directory, uuid.uuid4().hex, package)
        patch = file.with_suffix(".patch")
        fallback = None
        if job["review_backend"] == "ocr":
            roles = effective_roles(self.e.cfg, project_root=folder.root)
            candidate = fallback_identity(self.e.cfg, roles, "ocr", "reviewer")
            if candidate and worker_blocked_until(self.e.store, self.e.cfg, time.time(), runtime="ocr"):
                fallback = candidate
        if job["review_backend"] == "ocr" and not fallback:
            # Task 8b: the same evidence package, reviewed by OCR — no Pi
            # reviewer call is created anywhere on this path.
            return self.collect_ocr_review(job, final, folder, base, head, file, package, stage)
        skills = list(stage.get("skills", []))
        review_stage = {"title": stage["title"],
                        "task": "Read evidence package: " + str(file)
                                + "; diff hunks in plain text: " + str(patch),
                        "acceptance": "Return spec and quality verdicts with evidence for the exact snapshot range",
                        "role": "final_review" if final else "task_review", "skills": skills}
        result = self.e.workers.start(job["folder"], review_stage, REVIEW_TOOLS, grants=self.e.grants(job),
                                      job=job["id"], since=head, mode="superpowers", review_head=head,
                                      integration_manifest=job.get("review_retry_integrations"),
                                      graph_binding=job.get("review_retry_graph"))
        if self.started(job, result):
            job.update(review_candidate=head, review_base=base, review_package=str(file),
                       review_source_base=result["base"])
            job.setdefault("review_calls", []).append(result["call_id"])
            self.save(job)
            return True
        return False

    def collect_ocr_review(self, job, final, folder, base, head, file, package, stage):
        """The OCR review step (Task 8b): synchronous, no Pi reviewer call.
        The version-1 result becomes the job's independent review through the
        recorded review record. An incomplete result — unknown completeness,
        a deadline, a tree that changed during the run — still reaches the
        main decision, which can never approve it; complete blocking
        findings feed back to the implementer exactly like Pi findings, under
        the same auto-fix round limits. Specification acceptance is recorded
        by the main decision on approval, never synthesized here."""
        review = self.e.workers.ocr_review(folder, package, file, final=final,
                                           title=stage["title"])
        result = review.get("result") if isinstance(review.get("result"), dict) else {}
        job.update(worker_call=None, review_candidate=head, review_base=base,
                   review_package=str(file), independent_review=result,
                   review_backend="ocr")
        if review.get("review_id"):
            job.setdefault("review_calls", []).append(review["review_id"])
        self.save(job)
        if result.get("complete") is not True:
            # A hold: the decision receives the incomplete review and must
            # refuse approval; the implementer is never fed a failure it
            # cannot fix.
            job["phase"] = "final_decision" if final else "review"
            self.save(job)
            return True
        if (not final and not self.review_passes(result)
                and job.get("auto_fixes", 0) < self.e.cfg.auto_fix_rounds):
            from .loops import review_note
            return self.auto_fix(job, "review", review_note(result))
        job["phase"] = "final_decision" if final else "review"
        self.save(job)
        return True

    def collect_review(self, job, status, final=False):
        if status["state"] != "finished":
            if (status.get("failure") or {}).get("kind") == "setup":
                job["worker_call"] = None
                self.e.pause(job, "paused_config", status["failure"]["message"])
                return False
            if (status.get("failure") or {}).get("kind") != "exhausted" \
                    and WorkerCalls.report_repair_exhausted(status):
                # Recovery Task 1: an interrupted or failed reviewer repair is
                # not retried, and a fresh reviewer conversation is not silently
                # dispatched in its place; the manager must decide. A quota hold
                # keeps its own distinct pause through the ordinary path below.
                job["worker_call"] = None
                if status["state"] == "stopped" or (status.get("failure") or {}).get("kind") == "stopped":
                    self.e.pause(job, "paused_manual", f"Review call {status['call_id']} was stopped "
                                 "during its report repair; manager intervention required")
                else:
                    self.e.pause(job, "paused_error", f"Review call {status['call_id']} ended "
                                 f"{status['state']} after its one report repair; "
                                 "manager intervention required")
                return False
            # Keep the role/phase on a retry; never turn a failed reviewer into an implementer.
            # A graph-selected reviewer also keeps its pinned binding: the retry
            # reuses the same immutable candidate, so the same graph applies.
            phase = job["phase"]
            spec = self.e.workers.read(job["worker_call"])[1] or {}
            job["review_retry_integrations"] = spec.get("integrations")
            job["review_retry_graph"] = spec.get("graph")
            result = self.e.collect(job, status)
            job["phase"] = phase
            self.save(job)
            return result
        report = read_review_result(status["report"], "final_review" if final else "task_review")
        job.pop("review_retry_integrations", None)
        job.pop("review_retry_graph", None)
        if (report["reviewed_base"], report["reviewed_head"]) != (job["review_base"], job["review_candidate"]):
            raise ValueError("Reviewer reported a different evidence range")
        folder = Folder(job["folder"])
        if folder.tree(job["review_source_base"]) != folder.tree(job["review_candidate"]):
            raise ValueError("Review sources changed before the reviewer started")
        job.update(worker_call=None, independent_review=report)
        if report["status"] == "needs_context":
            # A held reviewer asks the user, never the fix budget: a
            # needs_context report must not consume an automatic round.
            job["phase"] = "final_review" if final else "task_review"
            self.save(job)
            return self.hold_input(job, report["questions"])
        if (not final and report["status"] == "done" and not self.review_passes(report)
                and not self.review_only_outer_host(report)
                and job.get("auto_fixes", 0) < self.e.cfg.auto_fix_rounds):
            # Task review only: a blocking review goes back to the same worker
            # conversation instead of the review phase, so no manager consult.
            # The final review always reaches the manager. A review blocked
            # only by outer-host checks (harness_issues/035) is never fed back
            # either: no sandboxed worker could run them, so they go to the
            # manager's decision below, with the checks listed. First the same
            # freshness guard decide() applies: a tree that changed during the
            # review (a user or main-agent edit) gets a fresh independent
            # review of the new tree — never an auto-fix round spent on
            # feedback about the stale reviewed tree (harness_issues/020).
            if folder.tree(self.snapshot(job, "Check review freshness")) != folder.tree(job["review_candidate"]):
                job["phase"] = "task_review"
                self.save(job)
                return True
            from .loops import review_note
            return self.auto_fix(job, "review", review_note(report))
        job["phase"] = "final_decision" if final else "review"
        self.save(job)
        return True

    def auto_fix(self, job, reason, feedback):
        """Send failed controller checks or a blocking review back to the same
        worker conversation (Task 4). The manager is woken only when everything
        passes or the budget runs out."""
        job["auto_fixes"] = job.get("auto_fixes", 0) + 1
        lines = [line.strip() for line in feedback.splitlines() if line.strip()]
        summary = (" | ".join(lines[1:-1]) or feedback)[:500]
        job.setdefault("auto_fix_history", []).append(
            {"round": job["auto_fixes"], "reason": reason, "summary": summary})
        # revision/max_revisions and stage_base stay untouched, so the retry is
        # not a manager revision and the next review covers the whole stage.
        job.update(phase="worker", feedback=feedback, resume_call=job["implementer_call"])
        self.save(job)
        self.e.store.event("auto_fix", job_id=job["id"], round=job["auto_fixes"], reason=reason)
        return True

    @staticmethod
    def ocr_review_passes(result):
        """The OCR gate (Task 8b): a round passes review only when the
        version-1 result is complete, its coverage covers every changed
        file, the quality verdict passes and no critical/important finding
        blocks. Unknown completeness never passes — it is a hold. There is no
        specification verdict to pass: spec acceptance is the manager's."""
        if not isinstance(result, dict) or result.get("backend") != "ocr":
            return False
        coverage = result.get("coverage") if isinstance(result.get("coverage"), dict) else {}
        return (result.get("complete") is True
                and coverage.get("complete") is True
                and result.get("quality_verdict") == "pass"
                and not any(isinstance(finding, dict)
                            and finding.get("severity") in ("critical", "important")
                            for finding in result.get("findings") or []))

    @classmethod
    def review_passes(cls, report):
        if isinstance(report, dict) and report.get("backend") == "ocr":
            return cls.ocr_review_passes(report)
        return (report["complete"] and report["spec_verdict"] == report["quality_verdict"] == "pass" and
                all(check["passed"] for check in report["checks"]) and
                not any(f["severity"] in ("critical", "important") for f in report["findings"]))

    @staticmethod
    def classify_failed_checks(report):
        """Split a review's failed checks into the ones only the outer host
        can run and the actionable rest (harness_issues/035).

        A check whose evidence, stripped of leading whitespace, starts with
        OUTER_HOST_EVIDENCE — the worker contract's marker for a check no
        sandbox can ever run — cannot be fixed by any worker round, so both
        fix paths (the interactive loop's review feedback and the headless
        auto-fix) use this split to keep such checks away from the
        implementer. The marker is a prefix, not an exact string: real
        reviewers append an explanation after OUTER_HOST_EVIDENCE, while a
        real failure that merely mentions the phrase later in its evidence
        stays actionable. review_passes itself stays strict: an
        outer-host check is still not a pass."""
        outer_host, actionable = [], []
        checks = report.get("checks") if isinstance(report, dict) else None
        for check in checks or []:
            if not isinstance(check, dict) or check.get("passed"):
                continue
            evidence = check.get("evidence")
            text = evidence if isinstance(evidence, str) else ""
            (outer_host if text.lstrip().startswith(OUTER_HOST_EVIDENCE) else actionable).append(check)
        return outer_host, actionable

    @classmethod
    def outer_host_checks(cls, report):
        """The failed reviewer checks only the outer host can run."""
        return cls.classify_failed_checks(report)[0]

    @classmethod
    def review_only_outer_host(cls, report):
        """Whether a review blocks only through outer-host checks: complete,
        both verdicts pass, no critical or important finding, and every failed
        check's evidence starting with OUTER_HOST_EVIDENCE. Such a review still
        does not pass (review_passes stays strict) — its failures belong to the
        manager, who runs the checks on the outer host, never to a fed-back
        worker round."""
        if not isinstance(report, dict) or report.get("complete") is not True:
            return False
        if report.get("spec_verdict") != "pass" or report.get("quality_verdict") != "pass":
            return False
        findings = report.get("findings") or []
        if any(isinstance(finding, dict) and finding.get("severity") in ("critical", "important")
               for finding in findings):
            return False
        outer_host, actionable = cls.classify_failed_checks(report)
        return bool(outer_host) and not actionable

    def review_graph_reference(self, job, folder):
        """Compact reference to the graph the reviewed evidence was checked
        against, or None (stage 5).

        The decision payload carries it only when the review call that
        produced the current independent report actually used a graph whose
        binding tree still equals the reviewed candidate's tree — so a
        reference never accompanies a review made without graph context, and
        never names a graph of some other snapshot. Reference only: no graph
        body, nodes, edges or vocabulary ever enter the payload.
        """
        calls = job.get("review_calls") or []
        if not calls:
            return None
        try:
            _, spec, _ = self.e.workers.read(calls[-1])
        except (ValueError, OSError, KeyError, json.JSONDecodeError):
            return None
        graph = (spec or {}).get("graph")
        if not isinstance(graph, dict) or not graph.get("binding"):
            return None
        try:
            if graph.get("tree") != folder.tree(job["review_candidate"]):
                return None
        except RuntimeError:
            return None
        return {"graph_id": graph.get("graph_id"), "binding": graph.get("binding"),
                "snapshot": graph.get("snapshot"), "tree": graph.get("tree"),
                "scope": graph.get("scope"),
                "query_command": graph_query_command(graph["binding"])}

    def decide(self, job, final=False):
        folder = Folder(job["folder"])
        before = self.snapshot(job, "Check review freshness")
        if folder.tree(before) != folder.tree(job["review_candidate"]):
            job["phase"] = "final_review" if final else "task_review"
            self.save(job)
            return True
        evidence = {"independent_review": job["independent_review"], "evidence_package": job["review_package"],
                    "final": final, "implementer_report": job.get("report")}
        if job.get("harness_checks") is not None:
            evidence["harness_checks"] = job["harness_checks"]
        # harness_issues/035: failed checks only the outer host can run are
        # listed for the decision — they were never auto-fed back, and no
        # sandboxed worker or reviewer could run them; only the host can.
        outer_host = self.outer_host_checks(job["independent_review"])
        if outer_host:
            evidence["outer_host_checks"] = outer_host
        if job.get("auto_fix_history"):
            evidence["auto_fix_history"] = job["auto_fix_history"]
        review_graph = self.review_graph_reference(job, folder)
        if review_graph:
            evidence["review_graph"] = review_graph
        if (job.get("independent_review") or {}).get("backend") == "ocr":
            # Task 8b: OCR findings never prove spec fulfilment — the approve
            # verdict is what records specification acceptance.
            evidence["specification_acceptance"] = ("the main decision records it; an OCR "
                                                     "review never decides it")
        decision = self.e.consult(job, REVIEW_INSTRUCTION +
            "\nReview independent findings and run the necessary integration/acceptance checks yourself. "
            "For final review, verify the complete approved objective before deciding. "
            "Do not treat a passed reviewer report alone as proof. "
            "outer_host_checks are failed checks only the outer host can run; the worker's sandbox "
            "skipped them by design — decide with that in mind, and never send them back to a worker.\n",
            evidence, REVIEW_V2_SCHEMA)
        checked = self.snapshot(job, "Main-agent decision")
        job.update(review=decision, reviewed=checked)
        if folder.tree(checked) != folder.tree(job["review_candidate"]):
            if final:
                if job.get("final_fix_count", 0) >= 1:
                    self.e.pause(job, "paused_review", "Main-agent edits invalidated review after the final correction wave")
                    return False
                job["final_fix_count"] = 1
            job["review_refreshes"] = job.get("review_refreshes", 0) + 1
            if job["review_refreshes"] > self.e.cfg.max_revisions:
                self.e.pause(job, "paused_review", "Repeated edits invalidated independent review")
                return False
            job["phase"] = "final_review" if final else "task_review"
            self.save(job)
            return True
        approved = (decision["verdict"] == "approve" and bool(decision["handoff"].strip()) and
                    self.review_passes(job["independent_review"]))
        if approved and (job.get("independent_review") or {}).get("backend") == "ocr":
            # Task 8b: the main decision records specification acceptance for
            # an OCR review, tied to the reviewed tree — the OCR findings
            # never proved it on their own.
            review = job["independent_review"]
            job["specification_acceptance"] = {
                "recorded_by": "main_decision", "backend": "ocr",
                "review": (job.get("review_calls") or [None])[-1],
                "reviewed_tree": review.get("reviewed_tree"),
                "reviewed_head": review.get("reviewed_head"),
                "at": self.e.clock()}
        self.e.request_permissions(job, decision["permission_requests"])
        if job["status"] == "paused_approval":
            return False
        if approved:
            if final:
                job.update(status="completed", compact=decision["handoff"], phase="finished")
                self.e.store.set_claim(job["repository"], None)
                self.e.store.event("job_completed", job_id=job["id"], final_review=job["independent_review"])
                self.e.docs_commit(job)
                self.save(job)
                return True
            return self.accept(job)
        feedback = decision["feedback"] + "\nIndependent review: " + json.dumps(job["independent_review"])
        if final:
            if job.get("final_fix_count", 0) >= 1:
                self.e.pause(job, "paused_review", "Final findings remain after the bounded correction wave")
                return False
            job["final_fix_count"] = 1
            job["final_fix_stage"] = {"title": "Correct final review findings", "task": feedback,
                "acceptance": "Address all blocking findings and verify the affected behavior", "role": "implement",
                "skills": decision["skills"], "worker_tools": decision["worker_tools"],
                "worker_cwd": decision["worker_cwd"], "required_tools": decision["required_tools"]}
            job.update(phase="final_fix", feedback=feedback)
        elif decision["verdict"] == "replan":
            if not decision["remaining_stages"]:
                raise ValueError("Replan needs non-empty remaining stages")
            if any(s["role"] not in ("investigate", "implement", "verify") for s in decision["remaining_stages"]):
                raise ValueError("The controller owns independent review roles")
            self.e.check_stages(job, decision["remaining_stages"])
            job.update(stages=job["stages"][:job["stage_index"]] + decision["remaining_stages"],
                       phase="worker", revision=0, stage_base=None, feedback=feedback,
                       auto_fixes=0, auto_fix_history=[])
        else:
            stage = job["stages"][job["stage_index"]]
            stage.update(skills=decision["skills"], worker_tools=decision["worker_tools"],
                         required_tools=decision["required_tools"], worker_cwd=decision["worker_cwd"])
            self.e.check_stages(job, [stage])
            job.update(phase="worker", feedback=feedback, revision=job["revision"] + 1,
                       resume_call=job["implementer_call"])
            if job["revision"] >= self.e.cfg.max_revisions:
                self.e.pause(job, "paused_review", "Revision limit reached")
                return False
        self.save(job)
        return True

    def accept(self, job):
        index = job["stage_index"]
        directory = self.e.store.root / "stages" / job["id"]
        directory.mkdir(parents=True, exist_ok=True)
        archive = {"stage": job["stages"][index], "report": job["report"], "review": job["review"],
                   "independent_review": job["independent_review"], "worker_calls": job["worker_calls"],
                   "review_calls": job.get("review_calls", []), "base": job["stage_base"], "accepted": job["reviewed"],
                   # Task 8b: the review backend this stage's reviews ran on,
                   # and the specification acceptance the main decision
                   # recorded when the OCR backend was involved.
                   "review_backend": job.get("review_backend"),
                   "specification_acceptance": job.get("specification_acceptance"),
                   # Graph references only (stage 5): the calls' bindings plus the
                   # job-level planning graph; [] when none, so old readers work.
                   "graphs": self.e.workers.graph_refs([*job["worker_calls"], *job.get("review_calls", [])])}
        if job.get("graph"):
            archive["job_graph"] = job["graph"]
        (directory / f"{index + 1:03}.json").write_text(json.dumps(archive, indent=2) + "\n")
        Folder(job["folder"]).set_ref(f"{REF_PREFIX}/{job['id']}/stage-{index + 1:03}", job["reviewed"])
        job.update(stage_index=index + 1, revision=0, compact=job["review"]["handoff"], stage_base=None,
                   report=None, review=None, independent_review=None, worker_calls=[], review_refreshes=0,
                   review_calls=[], feedback="", transient_attempts=0,
                   # A fresh stage gets a full auto-fix budget again (Task 4);
                   # its next review reads the configured backend afresh
                   # (Task 8b).
                   auto_fixes=0, auto_fix_history=[],
                   phase="final_review" if index + 1 == len(job["stages"]) else "worker")
        job.pop("review_backend", None)
        job.pop("specification_acceptance", None)
        self.save(job)
        self.e.store.event("stage_accepted", job_id=job["id"], stage=index + 1)
        seq = controller_event(self.e.store, "stage_accepted",
                               subject=f"{job['id']}:{index + 1}",
                               job_id=job["id"],
                               payload={"job_id": job["id"], "stage": index + 1,
                                        "stages": len(job["stages"])})
        self.e.enqueue_stage_refresh(job, index, seq)
        return True

    def advance(self, job):
        if not job.get("approved_spec"):
            return self.hold_input(job, ["Supply an approved specification with answer --spec."], "design")
        if not job.get("job_base"):
            job["job_base"] = self.snapshot(job, "Approved job baseline")
            self.save(job)
        phase = job["phase"]
        if phase == "plan":
            return self.plan(job)
        if phase in ("worker", "final_fix", "task_review", "final_review"):
            if job.get("worker_call"):
                status = self.e.workers.status(job["worker_call"])
                if status["state"] in ACTIVE:
                    return False
                if phase in ("task_review", "final_review"):
                    return self.collect_review(job, status, phase == "final_review")
                return self.collect_implementation(job, status, phase == "final_fix")
            if phase in ("task_review", "final_review"):
                return self.dispatch_review(job, phase == "final_review")
            return self.dispatch(job, phase == "final_fix")
        if phase in ("review", "final_decision"):
            return self.decide(job, phase == "final_decision")
        raise ValueError(f"Unknown integrated workflow phase: {phase}")
