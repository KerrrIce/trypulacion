"""The interactive fix loop (Task 3): one implementer call, the harness's own
stage checks and the independent review, with every failure fed back to the
same worker conversation until the fix rounds run out.

The first call starts synchronously (so every refusal comes back to the
manager immediately); a detached driver — `worker _loop ID`, launched exactly
like the worker runner — then waits for it, runs the checks' and reviewer's
failures back into the conversation, and ends the loop `passed` or
`needs_manager`. The manager is woken only when everything passes or the
round limit is reached.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .config import review_backend_of
from .folder import Folder
from .providers import loads_lenient
from .context import controller_event, short
from .sandbox import runner_env
from .worker import (ACTIVE, CALL_ID_RE, DIFF_SHOW_LIMIT, MAX_CONTEXT_LENGTH, PACKAGE_ROOT,
                     WorkerCalls, save_json)
from .workflow import SuperpowersWorkflow

#: How long the driver waits between two looks at a call or a stop request.
SLICE = 2.0
#: `--fix-rounds` and `auto_fix_rounds` bounds (the plan allows 0-5).
MAX_ROUNDS = 5
LOOP_STATES = ("running", "passed", "needs_manager", "stopped", "lost")

#: What the driver sends back when the harness's own checks failed. Task 4's
#: headless auto-fix imports these constants instead of copying them.
DO_NOT_WEAKEN = "Fix the cause. Do not weaken, skip or delete tests or checks to make them pass."
CHECKS_FEEDBACK = ("The harness ran your stage checks after you finished and these failed:\n"
                   "{failures}\n" + DO_NOT_WEAKEN)
REVIEW_FEEDBACK = ("An independent reviewer blocked this work (spec: {spec}, quality: {quality}):\n"
                   "{findings}\n" + DO_NOT_WEAKEN)
OCR_REVIEW_FEEDBACK = ("An independent OCR review blocked this work (quality: {quality}):\n"
                       "{findings}\n" + DO_NOT_WEAKEN)
#: What the loop digest says about specification acceptance under the OCR
#: backend: the manager records it, never the review (Task 8b).
SPEC_ACCEPTANCE_NOTE = ("specification acceptance: manager (an OCR review never decides "
                        "it; record it with `trypulacion interactive accept --stage ID "
                        "--review CALL`)")


def checks_note(results):
    """The resume note for failed harness checks: each failed command and its
    bounded tail, capped like every worker note."""
    lines = []
    for item in results or []:
        if not isinstance(item, dict) or item.get("passed"):
            continue
        verdict = "timeout" if item.get("timed_out") else f"exit {item.get('exit_code')}"
        lines.append(f"$ {item.get('command')} ({verdict})")
        tail = str(item.get("tail") or "").strip()
        if tail:
            lines.append(tail)
    return CHECKS_FEEDBACK.format(failures="\n".join(lines) or "(no check results recorded)"
                                  )[:MAX_CONTEXT_LENGTH]


def ocr_finding_location(finding):
    """A finding's file:line location — `file`, `file:line` or
    `file:start-end` — the address every OCR finding carries."""
    path = str(finding.get("file") or "")
    start, end = finding.get("line_start"), finding.get("line_end")
    if start is None:
        return path
    location = f"{path}:{start}"
    if end is not None and end != start:
        location += f"-{end}"
    return location


def ocr_review_note(result):
    """The resume note for a blocking OCR review (Task 8b): every critical or
    important finding with its file:line. No specification verdict exists to
    quote — spec acceptance stays the manager's, never the implementer's
    target."""
    lines = []
    for finding in result.get("findings") or []:
        if isinstance(finding, dict) and finding.get("severity") in ("critical", "important"):
            lines.append(f"[{finding.get('severity')}] "
                         f"{ocr_finding_location(finding)}: "
                         f"{finding.get('evidence')} -> {finding.get('recommendation')}")
    return OCR_REVIEW_FEEDBACK.format(quality=result.get("quality_verdict"),
                                      findings="\n".join(lines) or "(no findings recorded)"
                                      )[:MAX_CONTEXT_LENGTH]


def review_note(report):
    """The resume note for a blocking review, either backend (Task 8b): the
    OCR result's findings with file:line, or the Pi report's findings and
    failed checks. Every critical or important finding the worker could act
    on is included, capped like every worker note. Outer-host-only checks
    are left out (harness_issues/035): no sandboxed worker can run them, so
    feeding them back would only waste a round."""
    if isinstance(report, dict) and report.get("backend") == "ocr":
        return ocr_review_note(report)
    lines = []
    for finding in report.get("findings") or []:
        if isinstance(finding, dict) and finding.get("severity") in ("critical", "important"):
            lines.append(f"[{finding.get('severity')}] {finding.get('file')}: "
                         f"{finding.get('evidence')} -> {finding.get('recommendation')}")
    _, actionable = SuperpowersWorkflow.classify_failed_checks(report)
    for check in actionable:
        lines.append(f"failed reviewer check {check.get('command')}: {check.get('evidence')}")
    return REVIEW_FEEDBACK.format(spec=report.get("spec_verdict"), quality=report.get("quality_verdict"),
                                  findings="\n".join(lines) or "(no findings recorded)"
                                  )[:MAX_CONTEXT_LENGTH]


def repair_note(status):
    """The suffix a call's digest carries when its one report repair was
    attempted without a valid report (recovery Task 1): the loop never
    continues such a conversation as implementation."""
    if WorkerCalls.report_repair_exhausted(status):
        return " after its one report repair; manager intervention required"
    return ""


class _StopRequested(Exception):
    """Raised inside drive() when the manager asked the loop to stop."""


class FixLoops:
    """Interactive automatic fixes above the worker runtime: the loop works the
    same for Pi and jcode calls, because it only ever uses start/resume/review."""

    def __init__(self, workers):
        self.workers = workers
        self.root = Path(workers.store.root) / "loops"

    # -- records -----------------------------------------------------------

    def is_loop(self, ident):
        """Whether `ident` names a loop of this runtime (not a worker call)."""
        return (isinstance(ident, str) and CALL_ID_RE.fullmatch(ident) is not None
                and (self.root / ident / "loop.json").exists())

    def _dir(self, loop_id):
        if not isinstance(loop_id, str) or not CALL_ID_RE.fullmatch(loop_id) \
                or not (self.root / loop_id / "loop.json").exists():
            raise ValueError(f"Unknown worker loop {loop_id}")
        return self.root / loop_id

    def load(self, loop_id):
        return json.loads((self._dir(loop_id) / "loop.json").read_text())

    def _save(self, record):
        save_json(self.root / record["loop_id"] / "loop.json", record)

    def save(self, loop_id, **changes):
        """Update fields of a loop record, like WorkerCalls.write_status."""
        record = self.load(loop_id)
        record.update(changes)
        self._save(record)
        return record

    def _log(self, loop_id, line):
        try:
            with (self.root / loop_id / "driver.log").open("a") as log:
                log.write(f"[{time.strftime('%H:%M:%S')}] {line}\n")
        except OSError:
            pass

    # -- starting a loop ---------------------------------------------------

    def start(self, folder, stage, tools=None, requires=(), cwd=None, grants=(), mode=None,
              review_spec=None, rounds=None, runtime=None, group=None, task=None, task_review=True):
        """Start the loop's first call synchronously, then spawn its driver.

        Every start refusal (needs_setup, needs_install, worker_drained,
        folder_busy) comes back exactly as a plain call's would, and no loop
        exists. `runtime` forwards the CLI's public per-call override to the
        first call; every resumed call keeps that call's own runtime.
        """
        rounds = self.workers.cfg.auto_fix_rounds if rounds is None else rounds
        if type(rounds) is not int or not 0 <= rounds <= MAX_ROUNDS:
            raise ValueError(f"Fix rounds must be a whole number from 0 to {MAX_ROUNDS}")
        spec_path = None
        if review_spec is not None:
            if (mode or self.workers.cfg.integration_mode) != "superpowers":
                raise ValueError("--review-spec needs integrated (superpowers) mode; "
                                 "review() refuses legacy calls")
            # Resolved to an absolute path here, before dispatch: the detached
            # driver runs from PACKAGE_ROOT, where a relative spec would not
            # exist (harness_issues/015).
            spec_path = Path(review_spec).expanduser().resolve()
            SuperpowersWorkflow.read_spec(spec_path)  # refuse an unusable spec before any call
        group_options = {"group": group, "task": task} if group is not None or task is not None else {}
        result = self.workers.start(folder, stage, tools, requires, cwd, grants, mode=mode,
                                    runtime=runtime, **group_options)
        if result.get("status") != "started":
            return result
        loop_id = uuid.uuid4().hex[:12]
        loop_dir = self.root / loop_id
        loop_dir.mkdir(parents=True)
        self._save({"loop_id": loop_id, "folder": result["folder"],
                    "review_spec": str(spec_path) if spec_path is not None and task_review else None,
                    # Task 8b: the review backend this loop was created with,
                    # read once here; resumed and repaired rounds keep it even
                    # if the profile flips afterwards.
                    "backend": review_backend_of(self.workers.cfg, project_root=Folder(folder).root),
                    "rounds_allowed": rounds, "rounds_used": 0,
                    "first_call": result["call_id"], "first_base": result.get("base"),
                    "current_call": result["call_id"], "rounds": [], "state": "running",
                    "reason": None, "failure": None, "driver_pid": None, "stop_requested": False,
                    "created_at": time.time(), "ended_at": None})
        with (loop_dir / "driver.log").open("w") as log:
            driver = self._spawn_driver(loop_id, log)
        self.save(loop_id, driver_pid=driver.pid if driver else None)
        self.workers.store.event("loop_started", loop_id=loop_id, folder=result["folder"],
                                 call_id=result["call_id"], rounds=rounds, review=bool(spec_path and task_review))
        controller_event(self.workers.store, "loop_started", subject=loop_id,
                         payload={"loop_id": loop_id, "call_id": result["call_id"],
                                  "folder": result["folder"], "rounds": rounds,
                                  "review": bool(spec_path and task_review)})
        self._log(loop_id, f"loop started: call {result['call_id']}, {rounds} fix rounds allowed")
        return {**result, "loop_id": loop_id}

    def _spawn_driver(self, loop_id, log):
        """The detached loop driver, launched like the worker runner after A4:
        same environment rule, own session, output to the loop's driver.log."""
        return subprocess.Popen(
            [sys.executable, "-m", "agent_harness", "--home", str(self.workers.home),
             "worker", "_loop", loop_id],
            cwd=PACKAGE_ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, env=runner_env(PACKAGE_ROOT))

    # -- the driver --------------------------------------------------------

    def drive(self, loop_id):
        """Drive one loop to its end. Runs detached as `worker _loop ID`, or
        in-process in tests; never raises: every failure ends the loop."""
        self._dir(loop_id)
        record = self.load(loop_id)
        if record["state"] != "running":
            return record
        stopped = threading.Event()

        def stop(signum, frame):
            stopped.set()

        signal.signal(signal.SIGTERM, stop)
        try:
            return self._drive(loop_id, record, stopped)
        except Exception as exc:  # a crashed driver must not leave a loop running forever
            detail = f"{type(exc).__name__}: {exc}"[:2000]
            self._log(loop_id, f"driver error: {detail}")
            record = self.load(loop_id)
            if record["state"] == "running":
                return self._finish(loop_id, record, "needs_manager", f"loop driver error: {detail}",
                                    failure={"kind": "error", "message": detail, "reset_at": None})
            return record

    def _drive(self, loop_id, record, stopped):
        while True:
            current = record["current_call"]
            active = current  # the call to stop when a pending stop lands mid-round
            entry = {"round": len(record["rounds"]) + 1, "implementer_call": current,
                     "checks_passed": None, "review_call": None, "spec_verdict": None,
                     "quality_verdict": None, "blocking": None, "fed_back": None}
            record["rounds"].append(entry)
            self._save(record)
            try:
                status = self._await(loop_id, current, stopped)
                self._log(loop_id, f"round {entry['round']}: call {current} ended {status['state']}")
                entry["checks_passed"] = status.get("checks_passed")
                if status["state"] != "finished":
                    return self._finish(loop_id, record, "needs_manager",
                                        f"worker call {current} ended {status['state']}"
                                        + repair_note(status),
                                        failure=status.get("failure"))
                report = self._report(status.get("report"))
                if not isinstance(report, dict) or report.get("complete") is not True:
                    detail = report.get("status") if isinstance(report, dict) else None
                    return self._finish(loop_id, record, "needs_manager",
                                        f"worker call {current} did not complete its work "
                                        f"({detail or 'incomplete'})")
                if status.get("checks_passed") is False:
                    if record["rounds_used"] >= record["rounds_allowed"]:
                        return self._finish(loop_id, record, "needs_manager",
                                            "fix rounds used up; checks still failing")
                    ended = self._fix_round(loop_id, record, entry, current,
                                            checks_note(status.get("harness_checks")), "checks",
                                            stopped)
                    if ended is not None:
                        return ended
                    continue
                self._gate(loop_id, stopped)  # a pending stop never turns into `passed`
                if not record["review_spec"]:
                    return self._finish(loop_id, record, "passed", None)
                self._gate(loop_id, stopped)  # ... nor into a review
                if self._folder_changed(record, status):
                    return self._finish(loop_id, record, "needs_manager",
                                        "folder changed during the loop")
                self._gate(loop_id, stopped)  # a stop that arrived during the freshness check
                review = self.workers.review(current, record["review_spec"],
                                             base_call=record["first_call"],
                                             backend=record.get("backend"))
                if review.get("backend") == "ocr":
                    # Task 8b: the OCR review ran synchronously — no reviewer
                    # call to await. The version-1 result gates the round.
                    outcome = self._ocr_round(loop_id, record, entry, current, review, stopped)
                    if outcome is not None:
                        return outcome
                    continue
                if review.get("status") != "started":
                    return self._refused(loop_id, record, "review", review)
                entry["review_call"] = review["call_id"]
                active = review["call_id"]
                self._save(record)
                reviewed = self._await(loop_id, active, stopped)
                self._log(loop_id, f"round {entry['round']}: review {review['call_id']} ended "
                                   f"{reviewed['state']}")
                if reviewed["state"] != "finished":
                    return self._finish(loop_id, record, "needs_manager",
                                        f"review call {review['call_id']} ended {reviewed['state']}"
                                        + repair_note(reviewed),
                                        failure=reviewed.get("failure"))
                review_report = self._report(reviewed.get("report"))
                if not isinstance(review_report, dict) or review_report.get("complete") is not True:
                    detail = review_report.get("status") if isinstance(review_report, dict) else None
                    return self._finish(loop_id, record, "needs_manager",
                                        f"reviewer did not complete its report "
                                        f"({detail or 'incomplete'})")
                entry["spec_verdict"] = review_report.get("spec_verdict")
                entry["quality_verdict"] = review_report.get("quality_verdict")
                entry["blocking"] = not SuperpowersWorkflow.review_passes(review_report)
                self._save(record)
                self._gate(loop_id, stopped)  # a pending stop outranks a passing review
                if not entry["blocking"]:
                    return self._finish(loop_id, record, "passed", None)
                # A review blocked only by checks no sandbox can run
                # (harness_issues/035): the implementer could change nothing,
                # so the loop ends for the manager, who runs them on the host.
                if SuperpowersWorkflow.review_only_outer_host(review_report):
                    commands = ", ".join(str(check.get("command"))
                                         for check in SuperpowersWorkflow.outer_host_checks(review_report))
                    return self._finish(loop_id, record, "needs_manager",
                                        "review passed; outer-host checks need the manager: "
                                        + commands)
                if record["rounds_used"] >= record["rounds_allowed"]:
                    return self._finish(loop_id, record, "needs_manager",
                                        "fix rounds used up; review still blocking")
                ended = self._fix_round(loop_id, record, entry, current, review_note(review_report),
                                        "review", stopped)
                if ended is not None:
                    return ended
            except _StopRequested:
                return self._stop_and_finish(loop_id, record, active)

    def _ocr_round(self, loop_id, record, entry, current, review, stopped):
        """One OCR review round (Task 8b). A round passes only when the
        version-1 result is complete, its coverage covers every changed file,
        its quality verdict passes and no critical/important finding blocks;
        the loop then ends `passed` meaning "checks and OCR quality passed;
        specification acceptance pending" — the manager records that, never
        the review. An incomplete result (unknown completeness, a deadline, a
        changed tree) holds the loop for the manager: never a pass and never
        a fed-back worker round. Blocking findings feed back to the
        implementer exactly like Pi findings, under the same round limits.
        Returns the finalized record, or None when a fix round continues."""
        result = review.get("result") if isinstance(review.get("result"), dict) else None
        entry["backend"] = "ocr"
        entry["review_call"] = review.get("review_id")
        if result is None:
            entry["quality_verdict"] = "unknown"
            entry["blocking"] = True
            self._save(record)
            return self._finish(loop_id, record, "needs_manager",
                                f"OCR review refused: {review.get('status')}",
                                failure=review.get("failure"))
        entry["spec_verdict"] = None  # never synthesized from OCR
        entry["quality_verdict"] = result.get("quality_verdict")
        entry["blocking"] = not SuperpowersWorkflow.review_passes(result)
        self._save(record)
        self._log(loop_id, f"round {entry['round']}: OCR review "
                           f"{review.get('review_id')} complete={result.get('complete')} "
                           f"quality={result.get('quality_verdict')}")
        self._gate(loop_id, stopped)  # a pending stop outranks a passing review
        if not entry["blocking"]:
            return self._finish(loop_id, record, "passed",
                                "checks and OCR quality passed; specification "
                                "acceptance pending (the manager records it)")
        failure = result.get("failure") or {}
        if result.get("complete") is not True:
            return self._finish(loop_id, record, "needs_manager",
                                "OCR review incomplete; held for the manager ("
                                + (failure.get("message") or "unknown completeness") + ")",
                                failure={"kind": failure.get("kind") or "incomplete",
                                         "message": failure.get("message"), "reset_at": None})
        if record["rounds_used"] >= record["rounds_allowed"]:
            return self._finish(loop_id, record, "needs_manager",
                                "fix rounds used up; review still blocking")
        return self._fix_round(loop_id, record, entry, current, review_note(result),
                               "review", stopped)

    def _fix_round(self, loop_id, record, entry, current, note, kind, stopped):
        """Resume the current call with `note`: None when the loop continues
        with the new call, the finalized record when a refusal ended it. A
        pending stop raises _StopRequested to the round's handler instead."""
        self._gate(loop_id, stopped)
        result = self.workers.resume(current, note)  # no runtime: pinned to the call's own
        if result.get("status") != "started":
            return self._refused(loop_id, record, "resume", result)
        record["rounds_used"] += 1
        entry["fed_back"] = kind
        record["current_call"] = result["call_id"]
        self._save(record)
        self.workers.store.event("loop_round", loop_id=loop_id, round=entry["round"], fed_back=kind,
                                 call_id=result["call_id"])
        self._log(loop_id, f"round {entry['round']}: fed {kind} failures back to {current}; "
                           f"resumed as {result['call_id']}")
        return None

    def _await(self, loop_id, call_id, stopped):
        """Wait for a call to end, in slices, honoring a stop request. A stop
        recorded while the call was ending outranks its terminal state: the
        driver must not observe a finished call into success, review or a
        resume (harness_issues/015)."""
        while True:
            status = self.workers.wait(call_id, SLICE)
            self._gate(loop_id, stopped)
            if status.get("state") not in ACTIVE:
                return status

    def _gate(self, loop_id, stopped):
        """Raise _StopRequested when a stop is pending at a phase boundary."""
        if stopped.is_set() or bool(self.load(loop_id).get("stop_requested")):
            raise _StopRequested()

    def _stop_and_finish(self, loop_id, record, call_id):
        self._log(loop_id, f"stop requested; stopping call {call_id}")
        try:
            self.workers.stop(call_id)
        except (ValueError, KeyError):
            pass
        deadline, status = time.monotonic() + 30, {}
        while True:
            try:
                status = self.workers.status(call_id)
            except (ValueError, KeyError):
                status = {}
            if status.get("state") not in ACTIVE or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        reason, failure = "Stopped by the manager", status.get("failure")
        if status.get("state") in ACTIVE:
            # The call outlived the stop deadline: the record must say so, so
            # the manager knows a call may still be running (019, finding 2).
            reason = f"stop timeout; call {call_id} still {status.get('state')}"
            failure = failure or {"kind": "stop_timeout", "message": reason, "reset_at": None}
        return self._finish(loop_id, record, "stopped", reason, failure=failure)

    def _folder_changed(self, record, status):
        """Whether the folder moved on from the current call's after snapshot
        before the review reads it (the manager's own edits, or anyone's)."""
        after = status.get("after")
        if not after:
            return True
        try:
            folder = Folder(record["folder"])
            scratch = Path(self.workers.scratch_root) / f"loop-{record['loop_id']}"
            now = folder.snapshot(None, f"trypulacion loop {record['loop_id']} freshness", scratch)
            return folder.tree(now) != folder.tree(after)
        except (RuntimeError, OSError, ValueError):
            return True

    def _refused(self, loop_id, record, what, result):
        """A refused resume or review ends the loop with that status."""
        status = result.get("status", "unknown")
        detail = {key: value for key, value in result.items() if key != "status"}
        return self._finish(loop_id, record, "needs_manager", f"{what} refused: {status}",
                            failure={"kind": status, "message": json.dumps(detail)[:2000],
                                     "reset_at": result.get("reset_at")})

    def _finish(self, loop_id, record, state, reason, failure=None):
        record.update(state=state, reason=reason, failure=failure, ended_at=time.time())
        self._save(record)
        self.workers.store.event("loop_ended", loop_id=loop_id, state=state, reason=reason,
                                 rounds_used=record["rounds_used"])
        controller_event(self.workers.store, "loop_ended", subject=loop_id,
                         payload={"loop_id": loop_id, "state": state,
                                  "reason": short(reason, 200) if reason else None,
                                  "rounds_used": record["rounds_used"]})
        self._log(loop_id, f"loop {state}: {reason or 'checks and review passed'}")
        return record

    @staticmethod
    def _report(text):
        try:
            return loads_lenient(text)
        except (ValueError, TypeError, AttributeError):
            return None

    # -- observing and controlling loops -----------------------------------

    def status(self, loop_id):
        """The loop record; a running loop whose driver is gone reads `lost`,
        with every call ID kept, so the manager can continue by hand."""
        record = self.load(loop_id)
        if record["state"] == "running":
            pid = record.get("driver_pid")
            young = time.time() - record.get("created_at", 0) < 30
            if not self.workers.alive(pid, loop_id) and not (pid is None and young):
                record["state"] = "lost"
                record["reason"] = record["reason"] or \
                    "the loop driver exited without ending the loop; its call IDs are kept"
        return record

    def wait(self, loop_id, timeout):
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            record = self.status(loop_id)
            if record["state"] != "running" or time.monotonic() >= deadline:
                return record
            time.sleep(min(SLICE, max(0.05, deadline - time.monotonic())))

    def stop(self, loop_id):
        """Ask a running loop to stop; its driver stops the current call."""
        record = self.load(loop_id)
        if record["state"] != "running":
            return {"loop_id": loop_id, "state": record["state"], "signalled": False}
        self.save(loop_id, stop_requested=True)
        pid = record.get("driver_pid")
        signalled = False
        if pid and self.workers.alive(pid, loop_id):
            try:
                os.kill(pid, signal.SIGTERM)
                signalled = True
            except OSError:
                pass
        else:
            # No driver to honor the request: stop the current call here.
            try:
                signalled = bool(self.workers.stop(record["current_call"]).get("signalled"))
            except (ValueError, KeyError):
                pass
        self.workers.store.event("loop_stop_requested", loop_id=loop_id)
        # The driver may have ended the loop while we signalled it; answer
        # from a fresh record so the response is truthful (019, finding 1).
        return {"loop_id": loop_id, "state": self.load(loop_id)["state"],
                "signalled": signalled}

    def show(self, loop_id, diff=False, trace=0):
        """The loop digest: header, rounds table, the last implementer call's
        digest and the last review's verdicts and findings."""
        record = self.status(loop_id)
        lines = [f"loop {loop_id}: {record['state']}"
                 + (f" ({record['reason']})" if record.get("reason") else ""),
                 f"rounds: {record['rounds_used']} of {record['rounds_allowed']} used"]
        if record.get("review_spec"):
            lines.append(f"review spec: {record['review_spec']}")
        if record.get("backend") == "ocr":
            lines.append(SPEC_ACCEPTANCE_NOTE)
        lines.append(f"folder: {record['folder']}")
        failure = record.get("failure")
        if failure:
            reset = (f" (usable again at {time.ctime(failure['reset_at'])})"
                     if failure.get("reset_at") else "")
            lines.append(f"failure [{failure.get('kind')}]: {failure.get('message')}{reset}")
        lines += ["", "rounds:",
                  "  round implementer    checks review         verdicts                  fed back"]
        for entry in record["rounds"]:
            checks = {True: "PASS", False: "FAIL"}.get(entry.get("checks_passed"), "-")
            if entry.get("spec_verdict") or entry.get("quality_verdict"):
                verdicts = (f"spec:{entry['spec_verdict']}, quality:{entry['quality_verdict']}"
                            if entry.get("spec_verdict") else
                            f"spec:manager, quality:{entry['quality_verdict']}")
            else:
                verdicts = "-"
            lines.append(f"  {entry['round']:<5} {entry['implementer_call']} {checks:<6} "
                         f"{entry.get('review_call') or '-':<14} {verdicts:<25} "
                         f"{entry.get('fed_back') or '-'}")
        if record.get("current_call"):
            try:
                lines += ["", self.workers.show(record["current_call"], trace=trace)]
            except (ValueError, OSError, KeyError, json.JSONDecodeError):
                pass
        reviews = [entry["review_call"] for entry in record["rounds"] if entry.get("review_call")]
        if reviews:
            try:
                lines += WorkerCalls.report_digest(self.workers.status(reviews[-1]),
                                                   reviews[-1])
            except (ValueError, OSError, KeyError, json.JSONDecodeError):
                pass
        if diff and record.get("first_base"):
            try:
                after = self.workers.status(record["current_call"]).get("after")
                if after:
                    text = Folder(record["folder"]).diff(record["first_base"], after)
                    note = (f"\n(diff truncated at {DIFF_SHOW_LIMIT} characters)"
                            if len(text) > DIFF_SHOW_LIMIT else "")
                    lines += ["", "diff (first call's base to the last call's after):",
                              (text[:DIFF_SHOW_LIMIT] or "(empty)") + note]
            except (RuntimeError, OSError, ValueError):
                pass
        return "\n".join(lines)
