"""Re-inject authoritative controller state after native compaction (Task 4).

The host's native compaction is the primary context mechanism; afterwards the
harness re-injects its own authoritative state, and the compacted summary is
never authority. This module builds that state: :func:`state_snapshot`
assembles the version-1 snapshot record purely from controller records (the
SQLite store plus the call/loop status files the runtime owns) — never from
imported assistant text or any summary — and :func:`render` turns it into the
bounded plain-text block the hook re-injects and ``trypulacion interactive
state`` prints.

Fresh-session handoff (owner generations, launch adapters) is deferred by the
amendment of 2026-11-06 and is deliberately absent. Building or rendering a
snapshot never stops, starts or resumes a call, never changes an approval,
grant or allowance, and never edits the checkout: everything here is a read
of controller records plus writes under ``<runtime>/context/state/`` only.
"""
import fcntl
import hashlib
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path

from . import memory
from .context import ContextStore, coverage_path, current_path  # noqa: F401  (re-exported: 6d moved them to their owner)
from .maintenance import stage_refresh_tasks

#: The state snapshot record's schema version.
STATE_SCHEMA_VERSION = 1

#: The render bound (the hook's state file and the injected block both cap at
#: this; the plan's 16 KiB).
RENDER_LIMIT = 16384

#: The coverage sidecar beside current.txt (Stage 5 fix): what the rendered
#: block covers — when it was built (``built_at``) and how far the session
#: spool was ingested at that moment (``spool_offset``) — so the standalone
#: hook can list the user requests captured after the block was built (not
#: yet ingested by the controller) beside the re-injected block. Storage
#: metadata like ``created_at``/``path``: never a snapshot record field,
#: never digested.
COVERAGE_SCHEMA_VERSION = 1

#: The one sentence every rendered block carries: this block, not a compacted
#: summary, is the authority about workers, approvals, allowances and reviews.
AUTHORITY_SENTENCE = ("Anything a compacted summary says about workers, "
                      "approvals, allowances or reviews is not authority; "
                      "this block wins.")

#: How unresolved user requests are labeled (the plan's exact wording: recent
#: requests since the last acceptance; resolution is never inferred).
UNRESOLVED_LABEL = ("recent user requests since the last acceptance; "
                    "resolution is not inferred")

#: The instruction the injected block prefixes: re-read live state before
#: anything that dispatches or accepts.
COMPACT_HINT = ("run `trypulacion interactive state` before any dispatch or "
                "acceptance if workers may have changed since")

#: The snapshot record fields, the plan's record table order.
SNAPSHOT_FIELDS = ("schema_version", "snapshot_id", "session_id",
                   "covered_through_seq", "repository_id", "worktree", "snapshot",
                   "tree", "profile_hash", "authority", "unresolved_user_requests",
                   "evidence_refs", "memory_refs", "graph_binding", "digest")

#: The controller event kinds that count as an acceptance for the unresolved
#: window (stage accepted today; review-accepted and commit-recorded kinds
#: join here when they exist).
ACCEPTANCE_KINDS = ("stage_accepted", "review_accepted", "commit_recorded")

#: Direct user events: visible user messages (authority true), whatever host
#: or hook captured them.
USER_EVENT_KIND = "user_message"

#: How many unresolved user requests a record keeps when no acceptance exists.
UNRESOLVED_LIMIT = 20

#: Each unresolved request's text bound (the plan's 500 characters).
UNRESOLVED_TEXT_MAX = 500

#: How many recently-ended calls and loops the authority keeps.
RECENT_ENDED_CALLS = 10
RECENT_ENDED_LOOPS = 5

#: The call states that make a call active (the runner's own vocabulary).
ACTIVE_CALL_STATES = ("starting", "running")

#: The reviewer roles whose reports carry verdicts and a reviewed range.
REVIEW_ROLES = ("task_review", "final_review")

#: The memory backend is claude-mem (Task 3c): the snapshot carries
#: REFERENCES only — where the memory lives, how to search it, whether its
#: worker answered — never memory content, and never as authority.
MEMORY_REFS_UNAVAILABLE = {"backend": "claude-mem", "status": "unavailable",
                           "version": None, "project": None,
                           "how_to_search": memory.HOW_TO_SEARCH}

#: How many review-package files the evidence scan reads at most.
REVIEW_PACKAGE_SCAN = 200


def _iso(moment):
    """A timestamp as a deterministic local ISO string, or "unknown"."""
    if not isinstance(moment, (int, float)) or moment <= 0:
        return "unknown"
    try:
        return datetime.fromtimestamp(moment).replace(microsecond=0).isoformat()
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _same_path(first, second):
    """Whether two paths name the same place, after realpath (the host's
    TMPDIR is a symlinked /var/folders path; only realpaths compare)."""
    try:
        return os.path.realpath(str(first)) == os.path.realpath(str(second))
    except (OSError, ValueError):
        return str(first) == str(second)


def digest_of(record) -> str:
    """The record's digest: sha256 of the canonical JSON of every snapshot
    field except ``digest`` itself (storage metadata like ``created_at`` and
    ``path`` is not part of the record and never digested)."""
    core = {key: record[key] for key in SNAPSHOT_FIELDS if key != "digest"
            and key in record}
    return hashlib.sha256(json.dumps(core, sort_keys=True,
                                     separators=(",", ":"), default=str)
                          .encode("utf-8")).hexdigest()


def _git(worktree, *args):
    import subprocess
    try:
        result = subprocess.run(["git", "-C", str(worktree), *args], text=True,
                                capture_output=True, timeout=10,
                                env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"))
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _head(worktree, session):
    """``(HEAD commit, its tree)`` of the worktree, or the session's recorded
    head when git cannot answer (a detached or missing worktree never fails
    the snapshot; the tree is then unknown)."""
    try:
        head = _git(worktree, "rev-parse", "HEAD")
        if not head:
            return session.get("head"), None
        return head, _git(worktree, "rev-parse", "HEAD^{tree}")
    except (RuntimeError, OSError):
        return session.get("head"), None


def _profile_hash(store, session):
    """The current manager-profile configuration hash: the sha256 of the
    profile config.json beside the runtime (exactly what enrollment
    recorded), or the session's recorded hash when the file is unreadable."""
    try:
        return hashlib.sha256((Path(store.root).parent / "config.json")
                              .read_bytes()).hexdigest()
    except OSError:
        return session.get("profile_hash")


# -- authority ---------------------------------------------------------------

def _call_entry(spec, status, active, call_id):
    """One worker call as an authority entry: ids, role, state, the checks
    result, and for a reviewer the verdicts and reviewed range; grants only
    while the call is active (they are what dispatch may still lean on)."""
    role = (spec.get("stage") or {}).get("role", "implement")
    entry = {"id": call_id, "role": role, "state": status.get("state"),
             "active": active,
             "checks_passed": status.get("checks_passed"),
             "complete": status.get("complete")}
    if active:
        entry["grants"] = list(spec.get("writable_paths") or [])
    if role in REVIEW_ROLES:
        report = status.get("report")
        report = json.loads(report) if isinstance(report, str) else None
        report = report if isinstance(report, dict) else {}
        verdicts = {key: report.get(key) for key in ("spec_verdict", "quality_verdict")}
        entry["review"] = {"spec_verdict": verdicts["spec_verdict"],
                           "quality_verdict": verdicts["quality_verdict"],
                           "reviewed_range":
                               [report.get("reviewed_base"), report.get("reviewed_head")]
                               if report.get("reviewed_base") else None}
        if report.get("backend") == "ocr":
            # Task 8b: an OCR review has no spec verdict by design — the
            # authority block names its backend so the digest never reads the
            # missing verdict as a Pi report's.
            entry["review"]["backend"] = "ocr"
    return entry


def _loop_entry(record, active):
    return {"id": record.get("loop_id"), "state": record.get("state"),
            "active": active, "current_call": record.get("current_call"),
            "rounds_used": record.get("rounds_used"),
            "rounds_allowed": record.get("rounds_allowed")}


def _calls_and_loops(store, worktree):
    """The running and recently-ended calls and loops of one worktree, from
    the runtime's own records only; another repository's calls never enter."""
    runtime = Path(store.root)
    calls, ended = [], []
    for path in sorted((runtime / "calls").glob("*/call.json")):
        spec = _read_json(path)
        status = _read_json(path.parent / "status.json")
        if not spec or not status:
            continue
        repository = spec.get("repository", spec.get("folder"))
        if not _same_path(repository or "", worktree):
            continue
        state = status.get("state")
        entry = _call_entry(spec, status, state in ACTIVE_CALL_STATES, path.parent.name)
        (calls if entry["active"] else ended).append(entry)
    # Recency by the call's own records (finished_at, else created_at): the
    # newest ended calls first, bounded to the recent window.
    def ended_at(call_id):
        status = _read_json(runtime / "calls" / str(call_id) / "status.json") or {}
        return status.get("finished_at") or status.get("created_at") or 0

    ended.sort(key=lambda entry: ended_at(entry["id"]), reverse=True)
    loops, ended_loops = [], []
    for path in sorted((runtime / "loops").glob("*/loop.json")):
        record = _read_json(path)
        if not record or not _same_path(record.get("folder") or "", worktree):
            continue
        entry = _loop_entry(record, record.get("state") == "running")
        (loops if entry["active"] else ended_loops).append(entry)
    ended_loops.sort(key=lambda entry: str(entry.get("id")), reverse=True)
    return {"active": calls, "recent_ended": ended[:RECENT_ENDED_CALLS],
            "loops_active": loops, "loops_ended": ended_loops[:RECENT_ENDED_LOOPS]}


def _authority(store, worktree) -> dict:
    """(internal; the public name is :func:`state_authority`)"""
    return state_authority(store, worktree)


def _folder_lock_held(path):
    """Whether the folder lock's flock is really held: a short-lived
    non-blocking **shared** flock on a read-only descriptor opened without
    creating the file. ``BlockingIOError`` means an exclusive holder exists
    (held, ``True``); success means nothing holds it (``False``, the probe
    lock released at once); any other ``OSError`` means the state is unknown
    (``None``)."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY)
        # A concurrent worker start in the microseconds this shared probe is
        # held could see the folder busy once; the start path already reports
        # that as retryable.
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        # The probe failed another way (the file vanished, permissions): the
        # state is unknown, so today's behaviour stands (report the holder).
        return None
    finally:
        if fd is not None:
            os.close(fd)


def state_authority(store, worktree) -> dict:
    """The controller-generated authority for one worktree: running and
    recently-ended calls and loops (ids, role, state, current call, checks
    result, review verdicts and reviewed range), grants of active calls,
    pending approvals, consumed allowances, maintenance tasks and the folder
    lock holder — built only from controller records, never from imported
    assistant text or a summary."""
    found = _calls_and_loops(store, worktree)
    pending, consumed = [], []
    try:
        rows = store.approvals()
    except Exception:
        rows = []
    for row in rows:
        entry = {"id": row["id"], "job_id": row["job_id"], "kind": row["kind"],
                 "reason": row["reason"]}
        if row["status"] == "pending":
            pending.append(entry)
        else:
            consumed.append({**entry, "status": row["status"],
                             "applied": bool(row["applied"])})
    maintenance = []
    try:
        for row in store.db.execute(
                "SELECT task_id, state, notes_sync FROM maintenance_tasks "
                "WHERE worktree=? ORDER BY created_at", (str(worktree),)).fetchall():
            maintenance.append({"task_id": row[0], "state": row[1],
                                "notes_sync": row[2]})
    except Exception:
        pass  # a store from before Task 3b: no maintenance tasks exist
    lock = None
    key = hashlib.sha256(str(worktree).encode()).hexdigest()[:16]
    lock_path = Path(store.root) / "locks" / f"{key}.lock"
    holder = _read_json(lock_path)
    # The OS releases the flock when the holder exits but the file's text
    # stays, so the holder is reported only while the flock is really held
    # (an unknown probe outcome keeps today's report).
    if holder and holder.get("holder") \
            and _folder_lock_held(lock_path) is not False:
        lock = {"holder": holder["holder"], "since": holder.get("since")}
    return {"calls": [*found["active"], *found["recent_ended"]],
            "loops": [*found["loops_active"], *found["loops_ended"]],
            "pending_approvals": pending, "consumed_allowances": consumed,
            "maintenance_tasks": maintenance, "lock_holder": lock}


def _unresolved(contexts, session_id):
    """Direct user events after the session's last acceptance-type controller
    event (the last UNRESOLVED_LIMIT when no acceptance exists), each with its
    seq, timestamp, bounded text and event ref. Resolution is never inferred:
    an event is unresolved exactly when nothing accepted after it."""
    last = contexts.event_stats(session_id)["last_seq"] or 0
    events = contexts.events_after(session_id, 0, max(last, 1)) if last else []
    acceptance = max((event["seq"] for event in events
                      if event["kind"] in ACCEPTANCE_KINDS), default=0)
    users = [event for event in events
             if event["kind"] == USER_EVENT_KIND and event.get("authority")]
    window = [event for event in users if event["seq"] > acceptance] \
        or users[-UNRESOLVED_LIMIT:]
    return [{"seq": event["seq"], "timestamp": event.get("timestamp"),
             "text": (event.get("payload") or {}).get("text", "")[:UNRESOLVED_TEXT_MAX],
             "event_ref": event.get("event_id")}
            for event in window[-UNRESOLVED_LIMIT:]]


def _mtime_of(path):
    """A path's mtime for sorting, 0 when it cannot be stat'ed — a package
    deleted between the glob and the sort (the Task 4 review carry-over)
    never raises."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def _evidence_refs(store, worktree, authority) -> list:
    runtime = Path(store.root)
    refs = []
    call_ids = set()
    for entry in authority["calls"]:
        call_ids.add(str(entry["id"]))
        refs.append(str(runtime / "calls" / str(entry["id"]) / "status.json"))
    for entry in authority["loops"]:
        refs.append(str(runtime / "loops" / str(entry["id"]) / "loop.json"))
    packages = sorted((runtime / "review-packages" / "interactive").glob("*.json"),
                      key=lambda path: _mtime_of(path), reverse=True)[:REVIEW_PACKAGE_SCAN]
    for package in packages:
        document = _read_json(package)
        if document and document.get("implementer_call") in call_ids:
            refs.append(str(package))
    return refs


def _binding_freshness(tree, head_tree):
    """Freshness of one stage binding relative to the current HEAD (Task 7b):
    ``matches_working_tree`` when the indexed tree is exactly HEAD's tree,
    ``stale_for_working_tree`` when the checkout moved past the accepted
    stage (baseline navigation only), ``historical`` for an older ready
    binding reported beside a refresh that is not current, and
    ``uncertain`` when HEAD's tree could not be resolved at all (8a review
    carry-over) — never a confident stale claim without a tree to compare."""
    if head_tree is None:
        return "uncertain"
    if tree == head_tree:
        return "matches_working_tree"
    return "stale_for_working_tree"


def _stage_binding_summary(task, refresh, freshness):
    """The reportable form of one settled ready stage refresh (Task 7b)."""
    return {"id": (Path(refresh.get("binding") or "").stem or None)
            if refresh.get("binding") else None,
            "graph_id": refresh.get("graph_id"),
            "snapshot": refresh.get("snapshot"),
            "tree": refresh.get("tree"),
            "scope": refresh.get("scope"),
            "captured_at": refresh.get("refreshed_at"),
            "path": refresh.get("binding"),
            "stage_id": (task.get("artifacts") or {}).get("stage", {}).get("stage_id"),
            "task_id": task.get("task_id"),
            "freshness": freshness}


def _stage_refresh_report(store, session, head_tree):
    """The graph_binding report from the worktree's accepted-stage refreshes
    (Task 7b), or None when the worktree has none.

    The NEWEST refresh decides. A settled ready/reused refresh reports its
    stage binding with freshness relative to the current HEAD. A pending
    (queued/running), held or failed refresh is reported explicitly as such
    — never as current — with the newest older ready binding kept as
    ``historical`` evidence (an older graph proves only its own tree)."""
    worktree = session.get("worktree") or ""
    tasks = [task for task in stage_refresh_tasks(store)
             if task.get("repository_id") == session.get("repository_id")
             and _same_path(task.get("worktree") or "", worktree)]
    if not tasks:
        return None
    ordered = sorted(tasks, key=lambda task: (task.get("created_at") or 0,
                                               task["task_id"]), reverse=True)
    task = ordered[0]
    refresh = (task.get("artifacts") or {}).get("graph")
    stage_id = (task.get("artifacts") or {}).get("stage", {}).get("stage_id")
    settled = isinstance(refresh, dict)
    if task.get("state") not in ("done", "failed", "held") or not settled:
        report = {"state": "pending", "task_id": task["task_id"], "stage_id": stage_id}
    elif refresh.get("state") == "held" or task.get("state") == "held":
        report = {"state": "held", "task_id": task["task_id"], "stage_id": stage_id,
                  "reason": refresh.get("reason") or (task.get("error") or {}).get("missing")}
    elif refresh.get("state") not in ("ready", "reused"):
        report = {"state": "failed", "task_id": task["task_id"], "stage_id": stage_id,
                  "reason": refresh.get("reason")}
    else:
        return _stage_binding_summary(task, refresh, _binding_freshness(refresh.get("tree"),
                                                                        head_tree))
    previous = next((older for older in ordered[1:]
                     if isinstance((older.get("artifacts") or {}).get("graph"), dict)
                     and (older["artifacts"]["graph"].get("state") in ("ready", "reused"))),
                    None)
    report["previous"] = _stage_binding_summary(
        previous, previous["artifacts"]["graph"], "historical") if previous else None
    return report


def _graph_binding(store, session, head_tree) -> dict | None:
    """The session worktree's reportable graph binding (Task 4 + Task 7b).

    The accepted-stage refreshes decide first (Task 7b): the newest one's
    stage binding with freshness relative to the current HEAD, or its
    explicit pending/held/failed state — never a not-current graph reported
    as current. Without any stage refresh the Task 4 behavior stands: the
    latest fresh (working-tree) binding document of the worktree, now with
    the same freshness disclosure. ``head_tree`` is the tree the caller's
    snapshot already resolved (7b review carry-over): the binding report
    never re-reads the worktree's HEAD a second time."""
    report = _stage_refresh_report(store, session, head_tree)
    if report is not None:
        return report
    directory = Path(store.root) / "graphs" / "bindings"
    if not directory.is_dir():
        return None
    latest = None
    for path in sorted(directory.glob("*.json")):
        document = _read_json(path)
        if not document or document.get("context") != "working_tree":
            continue
        repository = document.get("repository") or {}
        worktree = document.get("worktree") or {}
        if repository.get("id") != session.get("repository_id"):
            continue
        if worktree.get("root") and not _same_path(worktree["root"],
                                                   session.get("worktree") or ""):
            continue
        if latest is None or (document.get("captured_at") or 0) >= (latest[0] or 0):
            latest = (document.get("captured_at") or 0, path, document)
    if latest is None:
        return None
    _, path, document = latest
    return {"id": document.get("binding_id"), "graph_id": document.get("graph_id"),
            "snapshot": document.get("snapshot"), "tree": document.get("tree"),
            "captured_at": document.get("captured_at"), "path": str(path),
            "freshness": _binding_freshness(document.get("tree"), head_tree)}


# -- the snapshot ------------------------------------------------------------

def state_snapshot(store, session_id: str) -> dict:
    """Build the version-1 state snapshot record for one enrolled session.

    Everything comes from controller records — the store, the call/loop
    status files, the graph bindings the controller wrote — never from
    imported assistant text or a summary. The returned dict carries exactly
    :data:`SNAPSHOT_FIELDS`; ``created_at`` and ``path`` are storage metadata
    that :meth:`ContextStore.save_snapshot` attaches, never record fields.
    """
    contexts = ContextStore(store)
    session = contexts.session(session_id)
    if session is None:
        raise ValueError(f"Unknown context session {session_id}")
    worktree = session.get("worktree")
    head, tree = _head(worktree, session)
    authority = _authority(store, worktree)
    record = {"schema_version": STATE_SCHEMA_VERSION,
              "snapshot_id": uuid.uuid4().hex[:12],
              "session_id": session_id,
              "covered_through_seq": contexts.event_stats(session_id)["last_seq"] or 0,
              "repository_id": session.get("repository_id"),
              "worktree": worktree,
              "snapshot": head, "tree": tree,
              "profile_hash": _profile_hash(store, session),
              "authority": authority,
              "unresolved_user_requests": _unresolved(contexts, session_id),
              "evidence_refs": _evidence_refs(store, worktree, authority),
              "memory_refs": memory_refs(worktree, cfg=getattr(store, "cfg", None)),
              "graph_binding": _graph_binding(store, session, tree)}
    record["digest"] = digest_of(record)
    return record


def memory_refs(worktree, cfg=None):
    """The snapshot's memory reference block for one worktree (references
    only; Task 3c): claude-mem's project name for the worktree, the health
    of its local worker, and how to search it. Never raises."""
    try:
        if cfg is not None:
            from .plugins import resolve_plugins
            if not resolve_plugins(cfg, worktree)["claude_mem"]["enabled"]:
                return dict(MEMORY_REFS_UNAVAILABLE)
        if worktree:
            return memory.claude_mem_refs(worktree)
    except (OSError, ValueError, RuntimeError):
        pass
    return dict(MEMORY_REFS_UNAVAILABLE)


# -- rendering ---------------------------------------------------------------

def _fmt(value):
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _call_line(entry, short=False):
    parts = [f"- call {entry['id']} role={entry.get('role')} "
             f"state={entry.get('state')}"]
    if not short:
        parts.append(f" checks={_fmt(entry.get('checks_passed'))}"
                     f" complete={_fmt(entry.get('complete'))}")
        review = entry.get("review")
        if review:
            parts.append(f" review spec={_fmt(review.get('spec_verdict'))}"
                         f" quality={_fmt(review.get('quality_verdict'))}")
            if review.get("reviewed_range"):
                parts.append(" range={}..{}".format(*review["reviewed_range"]))
        grants = entry.get("grants")
        if grants:
            parts.append(" grants=" + ",".join(grants))
    return "".join(parts)


def _sections(snapshot):
    """``(header, critical, non_critical)`` line groups; deterministic for a
    given snapshot (sorted lists, stable formatting, no clocks)."""
    authority = snapshot.get("authority") or {}
    header = [
        "trypulacion authoritative harness state "
        f"(schema {snapshot.get('schema_version')})",
        f"session: {snapshot.get('session_id')}",
        f"repository: {snapshot.get('repository_id')}",
        f"worktree: {snapshot.get('worktree')}",
        f"covered through event seq: {snapshot.get('covered_through_seq')}",
        f"snapshot: {snapshot.get('snapshot')} tree: {snapshot.get('tree')}",
        f"digest: {snapshot.get('digest')}",
        f"built at: {_iso(snapshot.get('created_at'))}",
        AUTHORITY_SENTENCE, "",
    ]
    active = [entry for entry in authority.get("calls") or [] if entry.get("active")]
    ended = [entry for entry in authority.get("calls") or [] if not entry.get("active")]
    active_loops = [entry for entry in authority.get("loops") or [] if entry.get("active")]
    ended_loops = [entry for entry in authority.get("loops") or [] if not entry.get("active")]

    critical = []
    critical.append("active calls and loops:")
    critical.extend(_call_line(entry) for entry in sorted(active, key=lambda e: str(e["id"])))
    critical.extend(f"- loop {entry['id']} state={entry.get('state')} "
                    f"current_call={_fmt(entry.get('current_call'))} "
                    f"round={entry.get('rounds_used')}/{entry.get('rounds_allowed')}"
                    for entry in sorted(active_loops, key=lambda e: str(e["id"])))
    if not active and not active_loops:
        critical.append("- (none)")
    critical.append("")
    critical.append("pending approvals:")
    critical.extend(f"- {entry['id']} job={_fmt(entry.get('job_id'))} "
                    f"{entry.get('kind')}: {entry.get('reason')}"
                    for entry in authority.get("pending_approvals") or [])
    if not authority.get("pending_approvals"):
        critical.append("- (none)")
    critical.append("")
    critical.append("grants and allowances:")
    for entry in sorted(active, key=lambda e: str(e["id"])):
        if entry.get("grants"):
            critical.append(f"- call {entry['id']} grants: " + ", ".join(entry["grants"]))
    critical.extend(f"- allowance {entry['id']} job={_fmt(entry.get('job_id'))} "
                    f"{entry.get('kind')} {entry.get('status')} "
                    f"applied={_fmt(entry.get('applied'))}"
                    for entry in authority.get("consumed_allowances") or [])
    if not any(active) and not authority.get("consumed_allowances"):
        critical.append("- (none)")
    critical.append("")
    critical.append(f"unresolved user requests ({UNRESOLVED_LABEL}):")
    critical.extend(f"- seq={item['seq']} {_iso(item.get('timestamp'))} "
                    f"{item.get('text')} (event {item.get('event_ref')})"
                    for item in snapshot.get("unresolved_user_requests") or [])
    if not snapshot.get("unresolved_user_requests"):
        critical.append("- (none)")
    critical.append("")

    non_critical = []
    non_critical.append("recent ended calls:")
    non_critical.extend(_call_line(entry) for entry in ended)
    if not ended:
        non_critical.append("- (none)")
    non_critical.append("")
    non_critical.append("recent ended loops:")
    non_critical.extend(f"- loop {entry['id']} state={entry.get('state')}"
                        for entry in ended_loops)
    if not ended_loops:
        non_critical.append("- (none)")
    non_critical.append("")
    non_critical.append("maintenance tasks:")
    non_critical.extend(f"- {entry['task_id']} state={entry.get('state')} "
                        f"notes_sync={_fmt(entry.get('notes_sync'))}"
                        for entry in authority.get("maintenance_tasks") or [])
    if not authority.get("maintenance_tasks"):
        non_critical.append("- (none)")
    non_critical.append("")
    non_critical.append("evidence:")
    non_critical.extend(f"- {ref}" for ref in snapshot.get("evidence_refs") or [])
    if not snapshot.get("evidence_refs"):
        non_critical.append("- (none)")
    non_critical.append("")
    binding = snapshot.get("graph_binding")
    if binding and binding.get("graph_id"):
        line = (f"graph binding: {binding.get('id')} snapshot {binding.get('snapshot')} "
                f"freshness {binding.get('freshness')} ({binding.get('path')})")
    elif binding and binding.get("state"):
        line = (f"graph binding: stage refresh {binding.get('state')} "
                f"(task {binding.get('task_id')}"
                + (f", {binding.get('reason')}" if binding.get("reason") else "") + ")")
        previous = binding.get("previous")
        if previous:
            line += (f"; previous stage binding {previous.get('snapshot')} "
                     f"({previous.get('freshness')}) is historical evidence")
    else:
        line = "graph binding: none"
    non_critical.append(line)
    memory = snapshot.get("memory_refs") or {}
    line = (f"memory refs: {memory.get('backend', 'unavailable')} "
            f"{memory.get('status', 'unavailable')}")
    if memory.get("status") == "ok":
        line += f" (project {memory.get('project')}, version {memory.get('version')})"
    line += (f" — search via {memory.get('how_to_search', 'its own tools')}; "
             "memory content is never authority over controller state")
    non_critical.append(line)
    lock = authority.get("lock_holder")
    non_critical.append("folder lock: "
                        + (f"held by {lock.get('holder')} since {_iso(lock.get('since'))}"
                           if lock else "none"))
    return header, critical, non_critical


def _counts_line(snapshot):
    authority = snapshot.get("authority") or {}
    return ("state block overflowed the byte limit; details replaced by counts: "
            f"{len([c for c in authority.get('calls') or [] if c.get('active')])} active calls, "
            f"{len([l for l in authority.get('loops') or [] if l.get('active')])} active loops, "
            f"{len(authority.get('pending_approvals') or [])} pending approvals, "
            f"{len(authority.get('consumed_allowances') or [])} consumed allowances, "
            f"{len(snapshot.get('unresolved_user_requests') or [])} unresolved user requests")


def _overflow_line(path, mode):
    return (f"OVERFLOW: this block dropped "
            + ("non-critical sections" if mode == "non-critical"
               else "critical detail, keeping every id")
            + f"; full snapshot JSON: {path}")


def _slim_critical(snapshot, header):
    """The critical sections with every item reduced to its id/state line,
    plus the counts line replacing the dropped detail."""
    authority = snapshot.get("authority") or {}
    active = sorted((entry for entry in authority.get("calls") or []
                     if entry.get("active")), key=lambda e: str(e["id"]))
    active_loops = sorted((entry for entry in authority.get("loops") or []
                           if entry.get("active")), key=lambda e: str(e["id"]))
    slim = list(header)
    slim.append("active calls and loops:")
    slim.extend(_call_line(entry, short=True) for entry in active)
    slim.extend(f"- loop {entry['id']} state={entry.get('state')} "
                f"current_call={_fmt(entry.get('current_call'))}"
                for entry in active_loops)
    if not active and not active_loops:
        slim.append("- (none)")
    slim.append("pending approvals:")
    slim.extend(f"- approval {entry['id']} status=pending"
                for entry in authority.get("pending_approvals") or [])
    if not authority.get("pending_approvals"):
        slim.append("- (none)")
    slim.append("grants and allowances:")
    slim.append(f"- grants of {len([e for e in active if e.get('grants')])} active calls "
                f"omitted (counts below)")
    slim.extend(f"- allowance {entry['id']} {entry.get('status')}"
                for entry in authority.get("consumed_allowances") or [])
    slim.append(f"unresolved user requests ({UNRESOLVED_LABEL}):")
    slim.extend(f"- user request seq={item['seq']}"
                for item in snapshot.get("unresolved_user_requests") or [])
    if not snapshot.get("unresolved_user_requests"):
        slim.append("- (none)")
    slim.append(_counts_line(snapshot))
    return slim


def render(snapshot, limit_bytes: int = RENDER_LIMIT) -> str:
    """The bounded plain-text block for one snapshot record.

    Critical sections come first (active calls/loops, pending approvals,
    grants/allowances, unresolved user requests). Over the limit,
    non-critical sections drop first; if the critical items still do not fit,
    every critical item keeps its id and state line and the rest is replaced
    by counts — a critical item is never silently dropped — and the block
    ends with an explicit overflow line naming the full snapshot JSON path.
    Deterministic for a given snapshot; the result never exceeds the limit.
    """
    header, critical, non_critical = _sections(snapshot)
    limit = max(int(limit_bytes), 200)
    path = snapshot.get("path") or os.path.join(
        "context", "state", str(snapshot.get("session_id")),
        f"{snapshot.get('snapshot_id')}.json")

    def fits(lines):
        return len(("\n".join(lines) + "\n").encode("utf-8")) <= limit

    if fits(header + critical + non_critical):
        return "\n".join(header + critical + non_critical) + "\n"
    # Over the limit: drop whole non-critical sections from the end until the
    # rest (with its overflow line) fits.
    overflow = _overflow_line(path, "non-critical")
    kept = list(non_critical)
    while kept and not fits(header + critical + kept + [overflow]):
        cut = 0
        for index in range(len(kept) - 1, -1, -1):
            if kept[index] == "":
                cut = index
                break
        kept = kept[:cut]
    if fits(header + critical + kept + [overflow]):
        return "\n".join(header + critical + kept + [overflow]) + "\n"
    # The critical sections alone do not fit: every critical item keeps its
    # id and state line, the rest becomes counts, and the overflow line names
    # the full snapshot JSON path.
    overflow = _overflow_line(path, "critical")
    slim = _slim_critical(snapshot, header)
    if fits(slim + [overflow]):
        return "\n".join(slim + [overflow]) + "\n"
    minimal = header[:8] + [overflow, _counts_line(snapshot)]
    if fits(minimal):
        return "\n".join(minimal) + "\n"
    # Absolute floor: the header spine, the overflow line (whole), the counts.
    # A limit too small even for that gets a byte-exact block whose overflow
    # marker and path still lead — never a silently truncated block.
    floor = "\n".join([header[0], overflow, _counts_line(snapshot)]) + "\n"
    if len(floor.encode("utf-8")) <= limit:
        return floor
    return floor.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


# -- persistence and the state file ------------------------------------------
# The three state-file paths (6d) are context's storage layout — the same
# module that owns the context_snapshots table and the JSONL mirror — and
# are re-exported here for every caller that historically reached them
# through this module.


def _write_bounded(path, text):
    """Write ``text`` to ``path`` atomically; never raises (a state-file
    failure is capture trouble, not a controller failure)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def _spool_meta_offset(store, session_id) -> int:
    """The session spool's ingested byte offset from the controller's own
    ingest bookkeeping (meta ``context_spool:<session>``), 0 when nothing
    was ingested. Read BEFORE the snapshot is built, so the recorded
    coverage can only lag the block (a prompt listed twice), never claim
    bytes the block does not cover (a prompt lost)."""
    try:
        state = store.meta(f"context_spool:{session_id}")
    except Exception:
        return 0
    offset = state.get("offset") if isinstance(state, dict) else None
    if isinstance(offset, bool) or not isinstance(offset, (int, float)) \
            or offset < 0:
        return 0
    return int(offset)


def _covered_spool_offset(store, session_id, through_seq) -> int:
    """The spool byte offset the events through `through_seq` ingested: the
    end of the newest spool-sourced event's own line (its source_cursor
    names the line's start, so the line is measured from the spool itself).
    The line start when that one line cannot be measured — coverage is
    never overstated, so a recovered sidecar can only repeat one
    already-covered line, never lose one."""
    try:
        rows = store.db.execute(
            "SELECT source_cursor FROM context_events "
            "WHERE session_id=? AND seq<=? AND source_cursor LIKE 'spool:%'",
            (session_id, through_seq)).fetchall()
    except Exception:
        return 0
    last = None
    for (cursor,) in rows:
        try:
            position = int(str(cursor).split(":", 1)[1])
        except (IndexError, TypeError, ValueError):
            continue
        last = position if last is None else max(last, position)
    if last is None:
        return 0
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_"
                   for ch in str(session_id))
    try:
        with (Path(store.root) / "context" / "spool" / f"{safe}.jsonl").open("rb") as handle:
            handle.seek(last)
            line = handle.readline()
        if line.endswith(b"\n"):
            return last + len(line)
    except OSError:
        pass
    return last


def write_coverage(store, session_id, snapshot_id, built_at, spool_offset) -> None:
    """Record what the state file covers (current.json beside current.txt):
    ``built_at`` and the spool byte offset already ingested when the block
    was built. Fail open: a coverage failure never fails the refresh."""
    document = {"schema_version": COVERAGE_SCHEMA_VERSION,
                "session_id": str(session_id), "snapshot_id": snapshot_id,
                "built_at": built_at, "spool_offset": int(spool_offset)}
    path = coverage_path(store, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(document, sort_keys=True) + "\n",
                             encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def refresh_current(store, session_id) -> dict:
    """Build, persist and render one snapshot, rewrite the hook's state file
    and its coverage sidecar (``built_at`` and the spool byte offset already
    ingested when the block was built). Returns the stored record (with the
    storage metadata ``created_at`` and ``path``). The one controller-side
    write path: everything it writes lives under ``<runtime>/context/``."""
    spool_offset = _spool_meta_offset(store, session_id)
    record = state_snapshot(store, session_id)
    stored = ContextStore(store).save_snapshot(record)
    block = render(stored, limit_bytes=RENDER_LIMIT)
    _write_bounded(current_path(store, session_id), block)
    write_coverage(store, session_id, stored["snapshot_id"],
                   stored["created_at"], spool_offset)
    return stored


def ensure_current(store) -> None:
    """Recover a state file or its coverage sidecar a crash left missing or
    stale: when the session's newest persisted snapshot is newer than
    ``current.txt``, rewrite the file from that record, and rewrite the
    sidecar whenever it does not describe that snapshot — its spool offset
    from the snapshot's own covered events, so recovery never claims
    coverage the replayed block does not have. Never raises; creates
    nothing when no snapshot exists (the file is born on the first
    controller event or `interactive state`)."""
    try:
        contexts = ContextStore(store)
        session = contexts.current_session()
        if session is None:
            return
        session_id = session["session_id"]
        latest = contexts.latest_snapshot(session_id)
        if latest is None:
            return
        path = current_path(store, session_id)
        fresh = path.exists() \
            and path.stat().st_mtime >= (latest.get("created_at") or 0)
        sidecar = _read_json(coverage_path(store, session_id))
        covered = isinstance(sidecar, dict) \
            and sidecar.get("snapshot_id") == latest.get("snapshot_id") \
            and isinstance(sidecar.get("built_at"), (int, float)) \
            and isinstance(sidecar.get("spool_offset"), int) \
            and not isinstance(sidecar.get("spool_offset"), bool)
        if fresh and covered:
            return
        if not fresh:
            _write_bounded(path, render(latest, limit_bytes=RENDER_LIMIT))
        write_coverage(store, session_id, latest.get("snapshot_id"),
                       latest.get("created_at") or time.time(),
                       _covered_spool_offset(store, session_id,
                                             latest.get("covered_through_seq") or 0))
    except Exception:
        return  # recovery is best-effort; the next refresh supersedes it
