#!/usr/bin/env python3
"""Offline metric extraction for the manager token-saving test (Task 6).

Standard library only. Reads only the files it is given: a Codex rollout
(JSONL), a harness runtime directory (state.sqlite3 plus calls/, opened
read-only) and, for the auto-fix budget, the runtime's sibling config.json.
Nothing here invokes a model, and tool-call payloads are parsed strictly as
data — never executed or eval'd.

Usage:
  measure.py interactive --rollout FILE --runtime DIR --since EPOCH
  measure.py headless --runtime DIR --job ID

Each mode prints one JSON object and exits 0. Missing expected records,
malformed records or a changed log format exit non-zero with a message on
stderr — they never silently count as zero.

Classification (deterministic, first match wins; the order is the approved
class order wait, show, test, diff, dispatch, other):

1. A tool call named `wait` or `sleep` (Codex's wait/sleep tools) is a wait.
2. An `exec` custom_tool_call whose JS body drives `tools.write_stdin` is a
   wait: with no input characters it only waits for the session's output.
3. An `exec` custom_tool_call driving `tools.exec_command` is classified by
   its shell command, extracted as a JS string literal from the body:
   - a command whose every `;`/`&&`/`||`/newline-separated segment starts
     with `sleep`, `echo`, `true`, `:` or `wait` (e.g. the probe's
     `sleep 900; echo probe-done`) is a wait;
   - otherwise the patterns below, in order.
4. An `exec` body driving neither tool (e.g. the observed metadata-discovery
   wrapper `text(ALL_TOOLS.filter(x => /.../i.test(x.name)))`, which runs no
   shell command) is still a known format: it classifies as `other`.
5. Any other call (function_call arguments JSON or exec command text) matches
   these patterns, first match wins:
   - `worker wait`                          -> wait
   - `worker show`                          -> show
   - `unittest` or `pytest`                 -> test
   - `git diff`, `--diff` or `worker diff`  -> diff
   - `worker start`, `worker resume` or
     `worker review`                        -> dispatch
   - anything else                          -> other

An `exec` body driving `tools.exec_command` without a decodable `cmd`
string literal is a changed wrapper format and fails loudly; a body driving
neither tool runs no shell command and classifies as `other` (rule 4).
Tool outputs
(function_call_output / custom_tool_call_output) are never counted as calls;
call/output pairs are correlated by `call_id` only to measure wall time.

Headless job scoping: a manager consult (call_started with role "manager")
belongs to the job when the first `manager_decided` after it carries that
job_id, or — when no decision ever followed (a crashed or in-flight consult)
— when its command's `--cd` folder is the job's folder. Worker calls belong
to the job through `calls/<id>/call.json`'s `job` field. consult_after_red
counts a consult that directly follows the job's latest worker_call_finished
when that finish was red (failed controller checks, or a reviewer report that
blocks: not complete, a non-pass verdict, a failed check or a critical or
important finding — the report read from the reviewer's status.json either
as the embedded object or as its serialized JSON text, the real runtime's
shape) while the reconstructed auto-fix budget still had room.
The budget is reconstructed exactly from durable evidence: it starts empty
at job_queued, each auto_fix event spends one round, and it is refilled by
every stage_accepted event and by every replan decision — the two sites that
reset job['auto_fixes'] in the workflow — where the replan verdict is read
from the decided consult's durable decision record `calls/<id>/response.txt`
(bare JSON or one fenced object, as loads_lenient accepts). A decided
consult whose record is missing or unreadable, a job with no consult
records, or a decision without its consult record fails loudly instead of
returning deceptively valid zeros.
"""
import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

EXPECTED_MODEL = "gpt-6.1-terra"
EXPECTED_EFFORT = "high"
TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
CLASSES = ("wait", "show", "test", "diff", "dispatch", "other")
REVIEW_ROLES = ("task_review", "final_review")
DEFAULT_AUTO_FIX_ROUNDS = 2
WAIT_SEGMENT_WORDS = ("sleep", "echo", "true", ":", "wait")
CALL_ITEMS = ("function_call", "custom_tool_call")
OUTPUT_ITEMS = ("function_call_output", "custom_tool_call_output")

PATTERNS = (
    ("wait", re.compile(r"\bworker\s+wait\b")),
    ("show", re.compile(r"\bworker\s+show\b")),
    ("test", re.compile(r"\bunittest\b|\bpytest\b")),
    ("diff", re.compile(r"\bgit\s+diff\b|--diff|\bworker\s+diff\b")),
    ("dispatch", re.compile(r"\bworker\s+(?:start|resume|review)\b")),
)


class MeasureError(Exception):
    """A missing record, a malformed record or a changed log format."""


# -- shared helpers ------------------------------------------------------

def load_events(runtime):
    """Every event row of a Store-shaped runtime, oldest first, read-only."""
    database = Path(runtime) / "state.sqlite3"
    if not database.exists():
        raise MeasureError(f"no state.sqlite3 under runtime {runtime}")
    try:
        db = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MeasureError(f"cannot open {database} read-only: {exc}") from exc
    try:
        rows = db.execute("SELECT id, timestamp, kind, data FROM events ORDER BY id").fetchall()
    except sqlite3.Error as exc:
        raise MeasureError(f"no events table in {database}: {exc}") from exc
    finally:
        db.close()
    events = []
    for ident, timestamp, kind, data in rows:
        try:
            events.append({"id": ident, "timestamp": timestamp, "kind": kind,
                           "data": json.loads(data)})
        except ValueError as exc:
            raise MeasureError(f"event {ident} has malformed JSON data: {exc}") from exc
    return events


def load_job(runtime, job_id):
    database = Path(runtime) / "state.sqlite3"
    try:
        db = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MeasureError(f"cannot open {database} read-only: {exc}") from exc
    try:
        row = db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
    except sqlite3.Error as exc:
        raise MeasureError(f"no jobs table in {database}: {exc}") from exc
    finally:
        db.close()
    if not row:
        raise MeasureError(f"unknown job {job_id} in {database}")
    try:
        return json.loads(row[0])
    except ValueError as exc:
        raise MeasureError(f"job {job_id} has malformed state JSON: {exc}") from exc


def require_usage(usage, where):
    """A token usage mapping with the four required non-negative integers."""
    if not isinstance(usage, dict):
        raise MeasureError(f"{where}: usage is not an object")
    for field in TOKEN_FIELDS:
        value = usage.get(field)
        if type(value) is not int or value < 0:
            raise MeasureError(f"{where}: usage field {field} is {value!r}")


def call_spec(runtime, call_id):
    """calls/<id>/call.json of a worker call (its job and stage role)."""
    path = Path(runtime) / "calls" / call_id / "call.json"
    if not path.exists():
        raise MeasureError(f"missing {path} for worker call {call_id}")
    try:
        spec = json.loads(path.read_text())
    except ValueError as exc:
        raise MeasureError(f"malformed {path}: {exc}") from exc
    if not isinstance(spec, dict):
        raise MeasureError(f"malformed {path}: not an object")
    return spec


def call_status(runtime, call_id):
    path = Path(runtime) / "calls" / call_id / "status.json"
    if not path.exists():
        raise MeasureError(f"missing {path} for worker call {call_id}")
    try:
        status = json.loads(path.read_text())
    except ValueError as exc:
        raise MeasureError(f"malformed {path}: {exc}") from exc
    if not isinstance(status, dict):
        raise MeasureError(f"malformed {path}: not an object")
    return status


# -- rollout parsing and classification ---------------------------------

def parse_timestamp(timestamp, where):
    if not isinstance(timestamp, str):
        raise MeasureError(f"{where}: timestamp is {timestamp!r}")
    try:
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MeasureError(f"{where}: unparseable timestamp {timestamp!r}") from exc


def read_rollout(path):
    try:
        text = Path(path).read_text()
    except OSError as exc:
        raise MeasureError(f"cannot read rollout {path}: {exc}") from exc
    records = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise MeasureError(f"rollout {path} line {number} is not JSON: {exc}") from exc
        if not isinstance(record, dict):
            raise MeasureError(f"rollout {path} line {number} is not an object")
        records.append((number, record))
    if not records:
        raise MeasureError(f"rollout {path} is empty")
    return records


def js_string_literal(body, start):
    """Decode the JS string literal at body[start] (data only, never eval)."""
    quote = body[start]
    escapes = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    out = []
    index = start + 1
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            following = body[index + 1]
            out.append(escapes.get(following, following))
            index += 2
            continue
        if char == quote:
            return "".join(out)
        out.append(char)
        index += 1
    raise MeasureError("unterminated string literal in exec wrapper input")


def exec_command_from_input(body):
    """The `cmd` string of a `tools.exec_command({...})` wrapper, as data."""
    marker = "tools.exec_command("
    position = body.find(marker)
    if position < 0:
        return None
    scan = re.compile(r"\bcmd\s*:")
    match = scan.search(body, position + len(marker))
    if not match:
        raise MeasureError("exec wrapper drives exec_command without a cmd literal")
    index = match.end()
    while index < len(body) and body[index].isspace():
        index += 1
    if index >= len(body) or body[index] not in "\"'":
        raise MeasureError("exec wrapper cmd is not a string literal")
    return js_string_literal(body, index)


def classify_command(command):
    """Classify a shell command string (never executed)."""
    segments = [segment.strip() for segment in re.split(r";|&&|\|\||\n", command)]
    segments = [segment for segment in segments if segment]
    if segments and all(segment.split()[0] in WAIT_SEGMENT_WORDS for segment in segments):
        return "wait"
    return classify_text(command)


def classify_text(text):
    for name, pattern in PATTERNS:
        if pattern.search(text):
            return name
    return "other"


def classify_call(name, payload):
    """Classify one tool call by its name and its argument/input payload."""
    if name in ("wait", "sleep"):
        return "wait"
    if name == "exec":
        body = payload
        if "tools.write_stdin" in body:
            return "wait"
        if "tools.exec_command" not in body:
            return "other"
        return classify_command(exec_command_from_input(body) or "")
    return classify_text(payload)


def interactive_metrics(rollout_path, runtime, since):
    records = read_rollout(rollout_path)

    contexts = 0
    model_turns = 0
    tokens = None
    calls = {}        # call_id -> {"class": ..., "ts": datetime}
    outputs = {}      # call_id -> datetime of the latest output
    for number, record in records:
        kind = record.get("type")
        where = f"rollout line {number}"
        if kind == "turn_context":
            payload = record.get("payload")
            if not isinstance(payload, dict):
                raise MeasureError(f"{where}: turn_context payload is not an object")
            model, effort = payload.get("model"), payload.get("effort")
            if not isinstance(model, str) or not isinstance(effort, str):
                raise MeasureError(f"{where}: turn_context lacks model/effort strings")
            if model != EXPECTED_MODEL:
                raise MeasureError(f"{where}: model is {model!r}, expected {EXPECTED_MODEL!r}")
            if effort != EXPECTED_EFFORT:
                raise MeasureError(f"{where}: effort is {effort!r}, expected {EXPECTED_EFFORT!r}")
            contexts += 1
        elif kind == "event_msg":
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            info = payload.get("info")
            if not isinstance(info, dict):
                continue
            usage = info.get("total_token_usage")
            require_usage(usage, f"{where}: token_count total_token_usage")
            model_turns += 1
            tokens = usage
        elif kind == "response_item":
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            item = payload.get("type")
            if item in CALL_ITEMS:
                name = payload.get("name")
                call_id = payload.get("call_id")
                argument = payload.get("arguments") if item == "function_call" else payload.get("input")
                if not isinstance(name, str) or not isinstance(call_id, str) \
                        or not isinstance(argument, str):
                    raise MeasureError(f"{where}: {item} lacks name/call_id/argument strings")
                calls[call_id] = {"class": classify_call(name, argument),
                                  "ts": parse_timestamp(record.get("timestamp"), where)}
            elif item in OUTPUT_ITEMS:
                call_id = payload.get("call_id")
                if not isinstance(call_id, str):
                    raise MeasureError(f"{where}: {item} lacks a call_id string")
                outputs[call_id] = parse_timestamp(record.get("timestamp"), where)

    if not contexts:
        raise MeasureError(f"no turn_context record in {rollout_path}")
    if model_turns == 0 or tokens is None:
        raise MeasureError(f"no token_count event with info in {rollout_path}")

    events = load_events(runtime)
    worker_calls = [event for event in events
                    if event["kind"] == "worker_call_started"
                    and (event["timestamp"] or 0) > since]
    if not worker_calls:
        raise MeasureError(
            f"no worker_call_started event after --since {since} in {runtime}")
    loops = sum(1 for event in events
                if event["kind"] == "loop_started" and (event["timestamp"] or 0) > since)

    by_class = {name: 0 for name in CLASSES}
    longest_wait = 0.0
    for call_id, call in calls.items():
        by_class[call["class"]] += 1
        if call["class"] == "wait" and call_id in outputs:
            longest_wait = max(longest_wait,
                               (outputs[call_id] - call["ts"]).total_seconds())

    return {
        "model": EXPECTED_MODEL,
        "effort": EXPECTED_EFFORT,
        "model_turns": model_turns,
        "tokens": {**{field: tokens[field] for field in TOKEN_FIELDS},
                   "uncached_input": tokens["input_tokens"] - tokens["cached_input_tokens"]},
        "tool_calls": sum(by_class.values()),
        "by_class": by_class,
        "worker_calls": len(worker_calls),
        "loops": loops,
        "per_worker_call": {name: round(by_class[name] / len(worker_calls), 3)
                            for name in CLASSES},
        "longest_wait_seconds": round(longest_wait, 3),
    }


# -- headless ------------------------------------------------------------

def consult_stdout_usage(runtime, call_id):
    """Summed turn.completed usage of one consult's codex stream."""
    path = Path(runtime) / "calls" / call_id / "stdout.log"
    if not path.exists():
        raise MeasureError(f"missing consult log {path}")
    totals = {field: 0 for field in TOKEN_FIELDS}
    completed = 0
    for number, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise MeasureError(f"{path} line {number} is not JSON: {exc}") from exc
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        completed += 1
        require_usage(event.get("usage"), f"{path} line {number}: turn.completed")
        for field in TOKEN_FIELDS:
            totals[field] += event["usage"][field]
    if not completed:
        raise MeasureError(f"no turn.completed event in {path}")
    return totals


def review_blocks(report, where):
    """The harness's review gate, recomputed from the reviewer's report.

    The real runtime stores the report as the reviewer's answer text — the
    v2 report object serialized as one JSON string — while synthetic
    fixtures may embed the object directly. Both forms gate identically:
    serialized text is decoded strictly as data (never eval'd), and a
    malformed serialization, a non-object or a missing report fails loudly
    instead of ever counting as green.
    """
    if isinstance(report, str):
        try:
            report = json.loads(report)
        except ValueError as exc:
            raise MeasureError(f"{where}: report is not valid JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise MeasureError(f"{where}: report is not an object")
    checks = report.get("checks")
    findings = report.get("findings")
    if not isinstance(checks, list) or not isinstance(findings, list):
        raise MeasureError(f"{where}: report lacks checks/findings lists")
    passes = (report.get("complete") is True
              and report.get("spec_verdict") == "pass"
              and report.get("quality_verdict") == "pass"
              and all(isinstance(check, dict) and check.get("passed") is True
                      for check in checks)
              and not any(isinstance(finding, dict)
                          and finding.get("severity") in ("critical", "important")
                          for finding in findings))
    return not passes


def auto_fix_budget(runtime):
    config = Path(runtime).parent / "config.json"
    try:
        value = json.loads(config.read_text()).get("auto_fix_rounds", DEFAULT_AUTO_FIX_ROUNDS)
    except (OSError, ValueError):
        return DEFAULT_AUTO_FIX_ROUNDS
    return value if type(value) is int and value >= 0 else DEFAULT_AUTO_FIX_ROUNDS


def consult_decision(runtime, call_id):
    """The verdict of a decided consult's durable decision record.

    `calls/<id>/response.txt` holds the answer the controller validated:
    bare JSON through codex --output-schema, or one fenced object. A review
    decision carries a verdict (approve/revise/replan; only replan resets the
    auto-fix budget); a plan decision carries stages/needs_input instead and
    never resets anything. Anything else is a changed format.
    """
    path = Path(runtime) / "calls" / call_id / "response.txt"
    if not path.exists():
        raise MeasureError(f"missing decision record {path} for consult {call_id}")
    text = path.read_text(errors="replace")
    decision = None
    try:
        decision = json.loads(text)
    except ValueError:
        fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.S)
        if fence:
            try:
                decision = json.loads(fence.group(1))
            except ValueError:
                decision = None
    if not isinstance(decision, dict):
        raise MeasureError(f"decision record {path} is not a JSON object")
    verdict = decision.get("verdict")
    if verdict is None and ("stages" in decision or "needs_input" in decision):
        return "plan"
    if verdict not in ("approve", "revise", "replan"):
        raise MeasureError(f"decision record {path} has unexpected verdict {verdict!r}")
    return verdict


def headless_metrics(runtime, job_id):
    job = load_job(runtime, job_id)
    events = load_events(runtime)
    budget = auto_fix_budget(runtime)
    job_cache = {}

    def job_of_call(call_id):
        if call_id not in job_cache:
            job_cache[call_id] = call_spec(runtime, call_id).get("job")
        return job_cache[call_id]

    # One walk in event order. Every manager consult gets a snapshot of the
    # job state at the moment it started; attribution is settled when the
    # consult's synchronous manager_decided (or, failing that, its --cd
    # folder) identifies the job. The timeline replays the budget exactly:
    # job_queued and stage_accepted refill it, every auto_fix event spends a
    # round, and every replan verdict — read from the decided consult's
    # durable decision record — refills it too.
    snapshots = []              # {consult, red, spent, job} per manager consult
    pending = []                # snapshots not yet closed by a decision
    timeline = []               # ("consult"|"decision"|"fix"|"reset", payload?)
    decided = 0
    orphan_decisions = 0
    auto_fixes = 0
    worker_calls = 0
    last_finish = None          # (call_id, finish data, stage role) for this job

    for event in events:
        kind, data = event["kind"], event["data"]
        if kind == "call_started" and data.get("role") == "manager":
            red = False
            if last_finish is not None:
                call_id, finish, role = last_finish
                if role in REVIEW_ROLES:
                    if finish.get("state") == "finished":
                        red = review_blocks(call_status(runtime, call_id).get("report"),
                                            f"calls/{call_id}/status.json")
                else:
                    red = finish.get("checks_passed") is False
            snapshots.append({"consult": data, "red": red, "spent": 0, "job": None})
            timeline.append(("consult", snapshots[-1]))
            pending.append(snapshots[-1])
        elif kind == "manager_decided":
            if data.get("job_id") == job_id:
                decided += 1
                if pending:
                    pending[-1]["job"] = job_id
                    timeline.append(("decision", pending[-1]))
                else:
                    orphan_decisions += 1
            pending = []
        elif kind == "auto_fix" and data.get("job_id") == job_id:
            auto_fixes += 1
            timeline.append(("fix", None))
        elif kind in ("stage_accepted", "job_queued") and data.get("job_id") == job_id:
            timeline.append(("reset", None))
        elif kind == "worker_call_started":
            call_id = data.get("call_id")
            if isinstance(call_id, str) and job_of_call(call_id) == job_id:
                worker_calls += 1
        elif kind == "worker_call_finished":
            call_id = data.get("call_id")
            if isinstance(call_id, str) and job_of_call(call_id) == job_id:
                last_finish = (call_id, data,
                               call_spec(runtime, call_id).get("stage", {}).get("role"))

    if orphan_decisions:
        raise MeasureError(
            f"{orphan_decisions} manager_decided event(s) for job {job_id} without a consult record")

    # Consults that never produced a decision (crashed or in-flight): keep
    # them only when their --cd boundary folder is this job's folder.
    job_folder = Path(job["folder"]).resolve() if isinstance(job.get("folder"), str) else None
    for snapshot in pending:
        command = snapshot["consult"].get("command")
        if not job_folder or not isinstance(command, list) or "--cd" not in command:
            continue
        index = command.index("--cd")
        target = command[index + 1] if index + 1 < len(command) else None
        if isinstance(target, str):
            try:
                if Path(target).resolve() == job_folder:
                    snapshot["job"] = job_id
            except OSError:
                pass

    consults = [snapshot for snapshot in snapshots if snapshot["job"] == job_id]
    if not consults:
        raise MeasureError(f"no manager consult records for job {job_id} in {runtime}")

    totals = {field: 0 for field in TOKEN_FIELDS}
    for snapshot in consults:
        consult = snapshot["consult"]
        model, effort = consult.get("model"), consult.get("effort")
        if model != EXPECTED_MODEL or effort != EXPECTED_EFFORT:
            raise MeasureError(
                f"consult {consult.get('call_id')} model/effort {model!r}/{effort!r} "
                f"differs from expected {EXPECTED_MODEL!r}/{EXPECTED_EFFORT!r}")
        usage = consult_stdout_usage(runtime, consult["call_id"])
        for field in TOKEN_FIELDS:
            totals[field] += usage[field]

    # Replay the budget in event order; consult snapshots record what was
    # spent when they started. A decided consult's verdict is durable
    # evidence: an unreadable record fails loudly rather than guessing.
    spent = 0
    for entry, payload in timeline:
        if entry == "consult":
            payload["spent"] = spent
        elif entry == "fix":
            spent += 1
        elif entry == "reset":
            spent = 0
        elif entry == "decision":
            if consult_decision(runtime, payload["consult"].get("call_id")) == "replan":
                spent = 0

    return {
        "consults": len(consults),
        "supervisor_tokens": totals,
        "manager_decided": decided,
        "auto_fix": auto_fixes,
        "worker_calls": worker_calls,
        "final_status": job.get("status"),
        "consult_after_red": sum(1 for snapshot in consults
                                  if snapshot["red"] and snapshot["spent"] < budget),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    interactive = modes.add_parser("interactive", help="metrics from a Codex rollout and runtime")
    interactive.add_argument("--rollout", required=True, type=Path)
    interactive.add_argument("--runtime", required=True, type=Path)
    interactive.add_argument("--since", required=True, type=float)
    headless = modes.add_parser("headless", help="metrics from a runtime and one job")
    headless.add_argument("--runtime", required=True, type=Path)
    headless.add_argument("--job", required=True)
    args = parser.parse_args(argv)
    try:
        if args.mode == "interactive":
            metrics = interactive_metrics(args.rollout, args.runtime, args.since)
        else:
            metrics = headless_metrics(args.runtime, args.job)
    except MeasureError as exc:
        print(f"measure: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(metrics, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
