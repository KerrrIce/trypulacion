"""The compaction-pressure policy, adapted from ECC's strategic-compact
(Stage 5, Task 5).

This module only decides WHEN to recommend a native compaction to the
manager. Native compaction stays the primary context mechanism, Task 4's
:mod:`agent_harness.restore` re-injects authoritative state after it, and
nothing here ever compacts, summarizes or calls a model. ECC's insight —
compact at logical phase boundaries instead of arbitrary auto-compact points,
with context pressure measured from real telemetry rather than tool-call
counts — is adapted as a pure decision plus two adapters:

- :func:`evaluate` is the pure decision. ``usage`` keeps three things apart:
  the context size (``context_tokens``), the host's own capacity or native
  auto-compact threshold (``capacity_tokens`` / ``compact_threshold_tokens``,
  each with the ``source`` that vouches for it), and the subscription quota
  (never read by the decision). A percentage is computed only from a reliable
  host-provided limit — a model-window guess or a byte count never becomes
  pressure — and ``compact`` additionally requires a phase-boundary event in
  ``activity`` (an approved planning completion, an accepted implementation
  stage — a loop that ended ``passed`` or an accepted review —, a resolved
  debugging milestone, or an explicit request).
- :func:`advise` is the controller-side glue (never-fail, like every context
  capture): it assembles ``usage`` from the session's newest ``host_usage``
  event and ``activity`` from controller records, evaluates, and — on
  ``compact``/``hold`` — writes one small advice file beside Task 4's
  ``current.txt`` for the standalone hook to deliver once per boundary.

ECC source: ``skills/strategic-compact/SKILL.md`` in the configured
``integration_sources.ecc`` checkout at commit ``d2ef2680``, MIT License
(Copyright (c) 2026 Affaan Mustafa); see ``docs/ECC_EXPERTISE_CATALOG.md``
for the attribution and the adapter qualification.
"""
import json
import math
import os
import re
import time
from pathlib import Path

from . import restore
from .context import ContextStore

#: The default policy from config (``context_policy.threshold``): recommend a
#: native compaction at a phase boundary at 80% of the earlier known host
#: context capacity or native auto-compaction budget.
DEFAULT_POLICY = {"threshold": 0.80}

#: ``measurement_source`` when no reliable host-provided limit exists: the
#: pressure is unknown and a percentage is never guessed.
UNAVAILABLE = "unavailable"

#: ``measurement_source`` when an explicit compaction/boundary request alone
#: drives the recommendation (pressure unknown).
EXPLICIT_REQUEST = "explicit_request"

#: The context-event kind the usage adapters emit (numbers and their sources
#: only, bounded; never payload text).
HOST_USAGE_KIND = "host_usage"

#: The marker of an explicit compaction request in a visible user message
#: (the host's own native compaction command, asked for).
COMPACT_REQUEST_MARKER = "/compact"


def explicit_request(text):
    """Whether `/compact` appears in the user's message as a standalone token
    or line (Task 5 review carry-over): a substring inside a word or URL — or
    a message merely mentioning the command — is not a request."""
    if not isinstance(text, str):
        return False
    return any(token.strip(".,!?;:\"'`()[]") == COMPACT_REQUEST_MARKER
               for token in re.split(r"\s+", text))

#: The bounded reminder the hook delivers (bytes).
REMINDER_MAX = 600

#: The advice file's read bound and schema version.
ADVICE_MAX_BYTES = 2048
ADVICE_SCHEMA = 1

#: The meta key prefix holding each session's last recommended boundary.
ADVICE_META_PREFIX = "context_advised:"

#: The ``host_usage`` event's stored payload keys. The context store redacts
#: every payload key whose name contains "token", so the STORED payload uses
#: these names and :func:`usage_payload`/:func:`usage_of_payload` translate
#: between them and the usage vocabulary ``evaluate`` reads (numbers and
#: their sources only, either way).
USAGE_PAYLOAD_KEYS = ("context_size", "capacity_limit", "compact_threshold", "via")


def _limit_stored(entry):
    if not isinstance(entry, dict):
        return None
    return {"limit": entry.get("tokens"), "source": entry.get("source")}


def _limit_of_stored(entry):
    if not isinstance(entry, dict):
        return None
    return {"tokens": entry.get("limit"), "source": entry.get("source")}


def usage_payload(measurement):
    """One measurement as the bounded ``host_usage`` payload (redaction-safe
    key names, numbers and their sources only — never payload text)."""
    measurement = measurement if isinstance(measurement, dict) else {}
    return {"context_size": measurement.get("context_tokens"),
            "capacity_limit": _limit_stored(measurement.get("capacity_tokens")),
            "compact_threshold": _limit_stored(measurement.get("compact_threshold_tokens")),
            "via": measurement.get("via")}


def usage_of_payload(payload):
    """A stored ``host_usage`` payload back in the usage vocabulary
    ``evaluate`` reads, or None when it carries no measurement."""
    if not isinstance(payload, dict):
        return None
    return {"context_tokens": payload.get("context_size"),
            "capacity_tokens": _limit_of_stored(payload.get("capacity_limit")),
            "compact_threshold_tokens": _limit_of_stored(payload.get("compact_threshold")),
            "via": payload.get("via")}


# -- the pure decision -------------------------------------------------------

def _threshold(policy):
    """The policy's threshold fraction, or the default when absent/invalid."""
    value = policy.get("threshold") if isinstance(policy, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not 0 < value <= 1:
        return DEFAULT_POLICY["threshold"]
    return float(value)


def _limit_entry(value):
    """``(tokens, source)`` of one capacity/threshold entry, or None when it
    is not a reliable host-provided limit (a missing source never vouches)."""
    if not isinstance(value, dict):
        return None
    tokens, source = value.get("tokens"), value.get("source")
    if type(tokens) is not int or tokens <= 0 \
            or not isinstance(source, str) or not source:
        return None
    return tokens, source


def effective_limit(usage):
    """``(tokens, source)`` of the EARLIER (smaller) reliable host-provided
    capacity or native compact threshold — the budget that fills first — or
    ``(None, None)``. Model-window guesses never enter: only entries the host
    itself provided count, each with the source that vouches for them."""
    usage = usage if isinstance(usage, dict) else {}
    # Threshold first, so a tie keeps the native budget's source (a valid
    # budget lowers the effective trigger, as ECC notes).
    candidates = []
    for key in ("compact_threshold_tokens", "capacity_tokens"):
        entry = _limit_entry(usage.get(key))
        if entry is not None:
            candidates.append((entry[0], entry[1]))
    if not candidates:
        return None, None
    return min(candidates, key=lambda candidate: candidate[0])


def unknown_reason(usage):
    """Why the pressure is unknown, for the status line and the reasons."""
    context = usage.get("context_tokens") if isinstance(usage, dict) else None
    if isinstance(context, bool) or not isinstance(context, int) or context < 0:
        return "no host usage telemetry yet"
    return ("no reliable host-provided capacity or compact threshold; a percentage "
            "is never guessed and a model window is never assumed")


def _pressure_text(context, limit):
    # Floored to one decimal (Task 5 review carry-over): a fraction strictly
    # below the threshold never displays as >= it (0.79995 -> 79.9%, not 80%).
    return f"{math.floor(1000.0 * context / limit) / 10:.1f}%"


def pressure_line(usage):
    """``<used>/<capacity> (<pct>%, source)`` for the status surface, or None
    when the pressure is unknown (the caller prints ``unknown (reason)``)."""
    if not isinstance(usage, dict):
        return None
    context = usage.get("context_tokens")
    if isinstance(context, bool) or not isinstance(context, int) or context < 0:
        return None
    limit, source = effective_limit(usage)
    if limit is None:
        return None
    return f"{context}/{limit} ({_pressure_text(context, limit)}, {source})"


def evaluate(usage, activity, policy=None):
    """The pure compaction-pressure decision. Returns exactly ``action``
    (``none`` | ``compact`` | ``hold``), ``reason``, ``measurement_source``
    and ``boundary_event_id``; performs no I/O.

    ``usage`` separates context size (``context_tokens``), the host-provided
    capacity/native threshold (``capacity_tokens`` / ``compact_threshold_tokens``
    with ``source``) and the subscription quota (ignored). ``activity`` carries
    ``boundaries`` (ordered ``{"event_id", "kind", "via"}``; the newest is the
    candidate), ``already_recommended`` (boundary ids a previous decision
    recommended), ``pending_approvals``, ``unresolved_user_requests``,
    ``worker_running_detached`` (a recorded detached worker never blocks) and
    ``manager_wait_active`` (a manager's active worker wait is not an idle
    host turn and never a boundary).
    """
    usage = usage if isinstance(usage, dict) else {}
    activity = activity if isinstance(activity, dict) else {}
    threshold = _threshold(policy)
    already = {item for item in activity.get("already_recommended") or []
               if isinstance(item, str)}
    boundaries = [item for item in activity.get("boundaries") or []
                  if isinstance(item, dict)
                  and isinstance(item.get("event_id"), str) and item["event_id"]]
    boundary = boundaries[-1] if boundaries else None
    context = usage.get("context_tokens")
    context_known = not isinstance(context, bool) \
        and isinstance(context, int) and context >= 0
    limit, limit_source = effective_limit(usage)
    result = {"action": "none", "reason": "",
              "measurement_source": limit_source if (context_known and limit) else UNAVAILABLE,
              "boundary_event_id": boundary["event_id"] if boundary else None}
    if boundary is None:
        wait_note = ("; a manager's active worker wait is not an idle host turn and "
                     "is not a boundary" if activity.get("manager_wait_active") else "")
        if context_known and limit:
            pressure = f"context pressure {context}/{limit} " \
                       f"({_pressure_text(context, limit)}, {limit_source})"
        else:
            pressure = f"context pressure is unknown ({unknown_reason(usage)})"
        result["reason"] = f"{pressure}; no phase boundary yet{wait_note}"
        return result
    if boundary["event_id"] in already:
        result["reason"] = f"boundary {boundary['event_id']} was already recommended"
        return result
    explicit = boundary.get("kind") == "explicit_request"
    if not context_known or limit is None:
        if explicit:
            result.update(action="compact", measurement_source=EXPLICIT_REQUEST,
                          reason="explicit compaction request at a boundary; the pressure "
                                 "itself is unknown (no reliable host-provided capacity "
                                 "or compact threshold)")
            return result
        result["reason"] = ("context pressure is unknown: " + unknown_reason(usage)
                            + "; no percentage is guessed")
        return result
    pressure = context / limit
    percent = _pressure_text(context, limit)
    if pressure < threshold:
        result["reason"] = (f"context pressure {percent} of {limit} ({limit_source}) is "
                            f"below the policy threshold {threshold:.0%}; no compaction "
                            f"recommended")
        return result
    if activity.get("pending_approvals"):
        result.update(action="hold",
                      reason=f"context pressure {percent} at a phase boundary "
                             f"({boundary['kind']}), but a user approval is pending; "
                             f"resolve it before compacting")
        return result
    if activity.get("unresolved_user_requests"):
        result.update(action="hold",
                      reason=f"context pressure {percent} at a phase boundary "
                             f"({boundary['kind']}), but a user request since the last "
                             f"acceptance is unanswered; answer it before compacting")
        return result
    worker_note = ("; a running detached worker does not block it"
                   if activity.get("worker_running_detached") else "")
    result.update(action="compact",
                  reason=f"context pressure {percent} of {limit} ({limit_source}) at a "
                         f"phase boundary ({boundary['kind']}); recommend a native "
                         f"compaction{worker_note}")
    return result


# -- the bounded reminder and the advice file --------------------------------

def _short(text, limit=160):
    text = text if isinstance(text, str) else str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def build_reminder(decision, usage):
    """The bounded (≤ :data:`REMINDER_MAX` bytes) reminder the hook delivers
    once per boundary: what the pressure is, that this is a phase boundary,
    save-and-verify first, and that after ``/compact`` the harness re-injects
    its authoritative state."""
    pressure = pressure_line(usage) or "unknown (no reliable host measurement)"
    reinjection = ("After /compact the harness re-injects authoritative state (the "
                   "injected block, or `trypulacion interactive state`, wins over "
                   "the compacted summary).")
    if decision.get("action") == "hold":
        text = (f"Context pressure: {pressure}. A native /compact would be "
                f"recommended at this phase boundary, but "
                f"{_short(decision.get('reason'))}. Resolve that first, save and "
                f"verify, then compact at the next boundary. {reinjection}")
    else:
        text = (f"Context pressure: {pressure}. This is a phase boundary — a good "
                f"moment for a native /compact. Save and verify first: stage or "
                f"commit pending work and run the stage checks before compacting. "
                f"{reinjection}")
    return text.encode("utf-8")[:REMINDER_MAX].decode("utf-8", errors="ignore")


def advice_path(store, session_id) -> Path:
    """The advice file, next to Task 4's ``current.txt``."""
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_"
                   for ch in str(session_id))
    return Path(store.root) / "context" / "state" / safe / "advice.json"


def _write_json_bounded(path, record):
    """Write ``record`` to ``path`` atomically and bounded; never raises
    (advice is capture trouble, never a controller failure)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(record, sort_keys=True)
        if len(text.encode("utf-8")) > ADVICE_MAX_BYTES:
            record = {**record, "reminder": record["reminder"][:REMINDER_MAX]}
            text = json.dumps(record, sort_keys=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def _policy(store):
    """The configured policy: ``context_policy.threshold`` from the profile
    config beside the runtime, else the default (a missing or invalid section
    never fails the controller path)."""
    try:
        document = json.loads((Path(store.root).parent / "config.json")
                              .read_text(encoding="utf-8"))
        section = document.get("context_policy") if isinstance(document, dict) else None
    except (OSError, ValueError):
        return dict(DEFAULT_POLICY)
    if not isinstance(section, dict):
        return dict(DEFAULT_POLICY)
    threshold = section.get("threshold", DEFAULT_POLICY["threshold"])
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) \
            or not 0 < threshold <= 1:
        return dict(DEFAULT_POLICY)
    return {"threshold": float(threshold)}


# -- assembling the inputs from controller records ---------------------------

def latest_usage(store, session_id):
    """The session's newest ``host_usage`` event (the adapters' numbers and
    sources, in the usage vocabulary ``evaluate`` reads), or None."""
    try:
        row = store.db.execute(
            "SELECT payload FROM context_events WHERE session_id=? AND kind=? "
            "ORDER BY seq DESC LIMIT 1", (session_id, HOST_USAGE_KIND)).fetchone()
    except Exception:
        return None
    if not row or not row[0]:
        return None
    try:
        payload = json.loads(row[0])
    except ValueError:
        return None
    return usage_of_payload(payload)


def _boundary_of(store, event):
    """One context event as a phase-boundary candidate, or None.

    The boundary kinds, per the plan: an approved planning completion (a
    decided ``spec`` approval), an accepted implementation stage (a loop that
    ended ``passed`` or an accepted review — a resolved debugging milestone
    is that same loop boundary), and an explicit compaction request in the
    user's own words. Worker starts, finishes, waits and pauses are never
    boundaries.
    """
    kind = event.get("kind")
    payload = event.get("payload") or {}
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        return None
    if kind == "stage_accepted":
        return {"event_id": event_id, "kind": "stage_accepted",
                "via": "accepted implementation stage"}
    if kind == "loop_ended" and payload.get("state") == "passed":
        return {"event_id": event_id, "kind": "loop_passed",
                "via": "loop ended passed (accepted stage / resolved debugging "
                       "milestone)"}
    if kind == "review_finished" and payload.get("spec_verdict") == "pass":
        return {"event_id": event_id, "kind": "review_accepted",
                "via": "review accepted"}
    if kind == "approval_decided" and payload.get("status") == "approved" \
            and _approval_kind(store, payload.get("approval_id")) == "spec":
        return {"event_id": event_id, "kind": "plan_approved",
                "via": "approved planning completion"}
    if kind == "user_message" and event.get("authority") \
            and isinstance(payload.get("text"), str) \
            and explicit_request(payload["text"]):
        return {"event_id": event_id, "kind": "explicit_request",
                "via": "explicit compaction request"}
    return None


def _approval_kind(store, approval_id):
    if not isinstance(approval_id, str):
        return None
    try:
        for row in store.approvals():
            if row["id"] == approval_id:
                return row["kind"]
    except Exception:
        return None
    return None


def session_activity(store, contexts, session_id):
    """The policy's activity view of one session, from controller records:
    every phase-boundary event in order, the pending approvals, the
    unanswered user requests since the last acceptance (Task 4's
    :func:`restore._unresolved` rule), whether a recorded detached worker is
    running (never a blocker), and the already-recommended boundary."""
    last = contexts.event_stats(session_id)["last_seq"] or 0
    events = contexts.events_after(session_id, 0, max(last, 1)) if last else []
    boundaries = [boundary for boundary in (_boundary_of(store, event)
                                            for event in events) if boundary]
    pending = 0
    try:
        pending = sum(1 for row in store.approvals() if row["status"] == "pending")
    except Exception:
        pending = 0
    try:
        unresolved = restore._unresolved(contexts, session_id)
    except Exception:
        unresolved = []
    running = False
    try:
        session = contexts.session(session_id) or {}
        worktree = session.get("worktree")
        if worktree:
            authority = restore.state_authority(store, worktree)
            running = any(entry.get("active") for entry in authority.get("calls") or [])
    except Exception:
        running = False
    advised = store.meta(ADVICE_META_PREFIX + session_id) if hasattr(store, "meta") else None
    already = [advised.get("boundary_event_id")] if isinstance(advised, dict) \
        and isinstance(advised.get("boundary_event_id"), str) else []
    # A manager's active `worker wait` is not an idle host turn and never a
    # boundary; the controller cannot observe the manager's foreground wait,
    # and waiting produces no context event at all, so the policy never
    # mistakes it for one.
    return {"boundaries": boundaries, "pending_approvals": pending,
            "unresolved_user_requests": unresolved,
            "worker_running_detached": running, "manager_wait_active": False,
            "already_recommended": already}


def advise(store, session_id=None):
    """Evaluate the policy for the enrolled session and, on ``compact`` or
    ``hold``, write the bounded advice file beside ``current.txt`` and record
    the last recommended boundary in meta. Never raises (a capture failure is
    never a controller failure); returns the decision, or None."""
    try:
        contexts = ContextStore(store)
        session = contexts.session(session_id) if session_id else contexts.current_session()
        if session is None:
            return None
        sid = session["session_id"]
        usage = latest_usage(store, sid) or {}
        activity = session_activity(store, contexts, sid)
        decision = evaluate(usage, activity, _policy(store))
        if decision["action"] not in ("compact", "hold"):
            return decision
        record = {"schema": ADVICE_SCHEMA,
                  "boundary_event_id": decision["boundary_event_id"],
                  "action": decision["action"],
                  "pressure": pressure_line(usage) or "unknown",
                  "reason": _short(decision["reason"]),
                  "reminder": build_reminder(decision, usage),
                  "decided_at": time.time()}
        _write_json_bounded(advice_path(store, sid), record)
        store.set_meta(ADVICE_META_PREFIX + sid,
                       {"boundary_event_id": decision["boundary_event_id"],
                        "action": decision["action"],
                        "decided_at": record["decided_at"]})
        return decision
    except Exception as exc:
        # Task 5 review carry-over: never raise, but never swallow silently
        # either — the capture gap is visible as an event (best-effort).
        try:
            store.event("context_capture_failed", context_kind="policy_advise",
                        stage="policy_advise", error=str(exc))
        except Exception:
            pass
        return None


def pressure_status(store):
    """The ``context pressure:`` line and the current policy decision for
    ``interactive session status``, or None without an enrolled session.
    Never raises."""
    try:
        contexts = ContextStore(store)
        session = contexts.current_session()
        if session is None:
            return None
        sid = session["session_id"]
        usage = latest_usage(store, sid) or {}
        activity = session_activity(store, contexts, sid)
        decision = evaluate(usage, activity, _policy(store))
        measured = pressure_line(usage) or f"unknown ({unknown_reason(usage)})"
        return {"line": f"context pressure: {measured}; "
                        f"policy decision: {decision['action']} ({decision['reason']})",
                "usage": usage or None, "decision": decision}
    except Exception:
        return None
