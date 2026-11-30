#!/usr/bin/env python3
"""Compare two arms of memory-context optimization runs (Stage 5 Task 9a).

Usage:
    python3 tests/context_test/measure.py BASELINE CANDIDATE --output RESULT.json

BASELINE and CANDIDATE are each a directory of run manifests
(``*.json``) of schema version 1 or 2, or one JSON file; every file
holds a single manifest or a JSON list of them, each validated on its
own. The result
is the plan's comparison report — quality, recovery, usage, output
volume, latency — with the plan's rules enforced:

- Unknown usage stays unknown, never zero: an actor whose usage a run did
  not learn compares as ``unknown`` with no delta, however many other
  runs reported numbers. A null (or missing) token field INSIDE an
  actor's usage propagates: that field is unknown for the actor's arm
  total too, and blocks a supported savings claim. A whole-actor null is
  an unknown actor: it is excluded from the claim's totals only when
  BOTH arms' paired runs leave it unknown; an actor the arms report
  asymmetrically — reported by one arm and unknown in the other, whether
  whole-actor or in only some of that arm's paired runs — blocks the
  claim, because counting the unknown side as zero would manufacture
  savings.
- Unknown output volume (schema version 2) stays unknown too, never
  zero: a run reports a volume field it could not measure as an
  explicit ``null``. That field's arm total is ``null`` as soon as ANY
  run of the arm leaves it unknown, and any comparison that would
  derive a difference or saving from it is reported unsupported naming
  the field, never a number. Version 1 keeps requiring integers, so
  every all-integer arm reports exactly as before.
- Failed and early-stopped runs are included and flagged, never dropped:
  a cheaper candidate may not be manufactured by discarding runs.
- A comparative savings claim is about ONE workload (the 9a review's
  manager decision): it needs at least three matched PAIRS within a
  single shared workload identity — runs with identical objectives,
  fixtures, checks and model identities (host/provider/model/effort) —
  never three pairs summed across mixed identities, and never a silent
  pick among several qualifying workloads (that holds: one workload at a
  time). Per shared workload identity the claim pairs exactly
  min(baseline, candidate) runs per arm, chosen deterministically by run
  id, and reports which runs were paired and which left out, with the
  per-identity pair counts — so a run-count difference alone can never
  look like savings. The claimed workload is named in ``claimed_workload``
  and only its paired runs are totaled; anything less says
  ``insufficient for a claim``.
- Output routing (Context Mode / RTK bytes) and compaction/re-injection
  are separate sections, so the cause of any saving stays visible.
- The output is deterministic for the same inputs: sorted keys, no clock
  of the measuring process, byte-identical across runs.

Standard library only; it reads nothing but the two arms and writes
nothing but the result file.
"""
import argparse
import json
import sys
from pathlib import Path

SCHEMA_VERSION = 1

#: The manifest schema versions this tool reads beside each other:
#: version 2 adds explicitly-unknown (``null``) output volume; version
#: 1 must behave exactly as before.
SUPPORTED_VERSIONS = (1, 2)

#: The actors whose raw usage a manifest reports (None/omitted = unknown).
ACTORS = ("manager", "workers", "reviewers", "maintenance", "ocr")

#: The token fields one actor's usage may carry.
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens")

#: The output-volume fields a manifest reports. Version 2 may report
#: any of them as an explicit ``null`` (unknown); version 1 requires a
#: non-negative integer.
VOLUME_FIELDS = ("raw_bytes", "displayed_bytes", "context_mode_bytes",
                 "rtk_bytes")

#: Fields every manifest must carry (either schema version).
REQUIRED_FIELDS = ("schema_version", "run_id", "source_hash", "profile_hash",
                   "toolchain_hash", "host", "provider", "model", "effort",
                   "objective", "fixtures", "checks", "acceptance", "receipts",
                   "calls", "usage", "output_volume", "durations", "artifacts",
                   "outcome")

#: The identity a repetition must share to count as matched (the plan's
#: "identical objectives, fixtures, checks and model identities").
MATCH_FIELDS = ("objective", "fixtures", "checks", "host", "provider",
                "model", "effort")

#: The statuses a run's outcome may report; anything else is a schema error.
OUTCOMES = ("completed", "failed", "early_stopped")

MIN_REPETITIONS = 3


class ManifestError(ValueError):
    """A malformed arm or manifest; the message names the run and field."""


# -- loading and validation ---------------------------------------------------

def load_manifest(path):
    """Every manifest in ``path`` (a .json file): one manifest object or
    a JSON list of them, each validated on its own; returns the list."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"{path}: unreadable JSON: {exc}") from exc
    records = document if isinstance(document, list) else [document]
    if not records:
        raise ManifestError(f"{path}: the file holds no run manifests")
    for record in records:
        if not isinstance(record, dict):
            raise ManifestError(f"{path}: every manifest must be an object")
        _validate(record, str(path))
    return records


def _validate(record, name):
    run_id = record.get("run_id", name)
    version = record.get("schema_version")
    if version not in SUPPORTED_VERSIONS:
        raise ManifestError(f"run {run_id}: unsupported manifest schema_version "
                            f"{version!r}; this tool reads versions "
                            f"{', '.join(str(v) for v in SUPPORTED_VERSIONS)}")
    for field in REQUIRED_FIELDS:
        if field not in record:
            raise ManifestError(f"run {run_id}: missing required field "
                                f"{field!r}")
    for field in ("source_hash", "profile_hash", "toolchain_hash"):
        if not isinstance(record[field], str) or not record[field]:
            raise ManifestError(f"run {run_id}: {field} must be a non-empty "
                                "string")
    for field in ("host", "provider", "model", "effort", "objective"):
        if not isinstance(record[field], str) or not record[field].strip():
            raise ManifestError(f"run {run_id}: {field} must be a non-empty "
                                "string")
    for field in ("fixtures", "checks", "artifacts"):
        value = record[field]
        if not isinstance(value, list) or not all(isinstance(item, str)
                                                  for item in value):
            raise ManifestError(f"run {run_id}: {field} must be a list of "
                                "strings")
    _validate_acceptance(run_id, record["acceptance"])
    _validate_receipts(run_id, record["receipts"])
    _validate_calls(run_id, record["calls"])
    _validate_usage(run_id, record["usage"])
    _validate_output_volume(run_id, record["output_volume"], version)
    _validate_durations(run_id, record["durations"])
    outcome = record["outcome"]
    if not isinstance(outcome, dict) or outcome.get("status") not in OUTCOMES:
        raise ManifestError(f"run {run_id}: outcome.status must be one of "
                            f"{', '.join(OUTCOMES)}")


def _validate_acceptance(run_id, value):
    if not isinstance(value, list):
        raise ManifestError(f"run {run_id}: acceptance must be a list")
    for entry in value:
        if not isinstance(entry, dict) or not isinstance(entry.get("criterion"), str) \
                or not isinstance(entry.get("passed"), bool):
            raise ManifestError(f"run {run_id}: every acceptance entry needs "
                                "a criterion string and a passed boolean")


def _validate_receipts(run_id, value):
    if not isinstance(value, list):
        raise ManifestError(f"run {run_id}: receipts must be a list")
    for entry in value:
        if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str):
            raise ManifestError(f"run {run_id}: every receipt needs a kind")


def _validate_calls(run_id, value):
    if not isinstance(value, dict):
        raise ManifestError(f"run {run_id}: calls must be an object of call-id "
                            "lists per actor")
    for actor, ids in value.items():
        if not isinstance(ids, list) or not all(isinstance(item, str)
                                                for item in ids):
            raise ManifestError(f"run {run_id}: calls.{actor} must be a list "
                                "of call ids")


def _validate_usage(run_id, value):
    if not isinstance(value, dict):
        raise ManifestError(f"run {run_id}: usage must be an object per actor")
    for actor in value:
        if actor not in ACTORS:
            raise ManifestError(f"run {run_id}: unknown usage actor "
                                f"{actor!r}; expected one of "
                                f"{', '.join(ACTORS)}")
    for actor, usage in value.items():
        if usage is None:
            continue  # unknown usage, honestly reported
        if not isinstance(usage, dict):
            raise ManifestError(f"run {run_id}: usage.{actor} must be an "
                                "object or null (unknown)")
        for field, count in usage.items():
            if field not in TOKEN_FIELDS:
                raise ManifestError(f"run {run_id}: unknown token field "
                                    f"{field!r} in usage.{actor}")
            if count is None:
                continue  # an unknown token field: it propagates, never 0
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise ManifestError(f"run {run_id}: usage.{actor}.{field} "
                                    "must be a non-negative integer or null")


def _validate_output_volume(run_id, value, version):
    if not isinstance(value, dict):
        raise ManifestError(f"run {run_id}: output_volume must be an object")
    for field in VOLUME_FIELDS:
        if version >= 2 and field not in value:
            raise ManifestError(f"run {run_id}: output_volume.{field} is "
                                "required in version 2; an unknown volume "
                                "must be an explicit null, not a missing "
                                "key")
        count = value.get(field)
        if count is None and version >= 2:
            continue  # an explicitly unknown volume: it propagates, never 0
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            what = ("a non-negative integer or null (unknown)"
                    if version >= 2 else "a non-negative integer")
            raise ManifestError(f"run {run_id}: output_volume.{field} must "
                                f"be {what}")


def _validate_durations(run_id, value):
    if not isinstance(value, dict):
        raise ManifestError(f"run {run_id}: durations must be an object")
    for field, seconds in value.items():
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) \
                or seconds < 0:
            raise ManifestError(f"run {run_id}: durations.{field} must be a "
                                "non-negative number")


def load_arm(path):
    """Every manifest of one arm: a directory of ``*.json`` files, or one
    JSON file — each file holds a manifest or a list of them, each
    validated on its own."""
    path = Path(path)
    if path.is_dir():
        files = sorted(path.glob("*.json"))
        if not files:
            raise ManifestError(f"{path}: the arm directory holds no .json "
                                "run manifests")
        records = []
        for file in files:
            records.extend(load_manifest(file))
        return records
    if path.is_file():
        return load_manifest(path)
    raise ManifestError(f"{path}: no such arm (give a directory of run "
                        "manifests or one JSON file)")


# -- the comparison -----------------------------------------------------------

def arm_summary(records):
    counts = {status: 0 for status in OUTCOMES}
    flagged = []
    for record in records:
        status = record["outcome"]["status"]
        counts[status] += 1
        if status != "completed":
            flagged.append(record["run_id"])
    return {"runs": len(records), "completed": counts["completed"],
            "failed": counts["failed"],
            "early_stopped": counts["early_stopped"],
            "flagged_runs": sorted(flagged)}


def usage_of_arm(records):
    """Per-actor token totals over EVERY run (failed runs included). A
    token field some present-usage run reports null is UNKNOWN for the
    arm — never summed as zero — and is listed in ``unknown_fields``;
    an actor a run reports null (or absent, or all-null) is an unknown
    actor for that run, counted in ``unknown_runs``."""
    arm = {"runs_counted": len(records)}
    for actor in ACTORS:
        totals = {field: 0 for field in TOKEN_FIELDS}
        unknown_fields = []
        known_runs = 0
        for record in records:
            usage = (record.get("usage") or {}).get(actor)
            if not isinstance(usage, dict):
                continue  # unknown actor in this run
            if all(usage.get(field) is None for field in TOKEN_FIELDS):
                continue  # an all-null actor is unknown too
            known_runs += 1
            for field in TOKEN_FIELDS:
                value = usage.get(field)
                if value is None:
                    if field not in unknown_fields:
                        unknown_fields.append(field)
                else:
                    totals[field] += value
        for field in unknown_fields:
            totals[field] = None
        arm[actor] = {"known_runs": known_runs,
                      "unknown_runs": len(records) - known_runs,
                      "unknown_fields": unknown_fields,
                      **totals}
    return arm


def usage_comparison(baseline, candidate):
    """Per-actor comparison; unknown stays unknown with no delta. An
    actor is comparable only when both arms know EVERY token field of
    it; a field either arm leaves unknown is listed in the entry."""
    comparison = {}
    for actor in ACTORS:
        one, two = baseline[actor], candidate[actor]
        unknown_fields = sorted(set(one["unknown_fields"])
                                | set(two["unknown_fields"]))
        known = (one["known_runs"] > 0 and two["known_runs"] > 0
                 and not unknown_fields)
        entry = {"unknown": not known,
                 "baseline_known_runs": one["known_runs"],
                 "candidate_known_runs": two["known_runs"]}
        if unknown_fields:
            entry["unknown_fields"] = unknown_fields
        if known:
            total_one = sum(one[field] for field in TOKEN_FIELDS)
            total_two = sum(two[field] for field in TOKEN_FIELDS)
            entry["baseline_tokens"] = total_one
            entry["candidate_tokens"] = total_two
            entry["delta_tokens"] = total_two - total_one
            if total_one:
                entry["delta_percent"] = round(
                    100.0 * (total_two - total_one) / total_one, 2)
        comparison[actor] = entry
    return comparison


def quality_of_arm(records):
    criteria = {}
    for record in records:
        for entry in record["acceptance"]:
            stats = criteria.setdefault(entry["criterion"],
                                        {"passed": 0, "runs": 0})
            stats["runs"] += 1
            stats["passed"] += 1 if entry["passed"] else 0
    return {"acceptance_criteria": len(criteria), "criteria": criteria,
            "completed_runs": sum(1 for record in records
                                  if record["outcome"]["status"] == "completed")}


def recovery_of_arm(records):
    gates = ["objective_restored", "unresolved_requests_restored",
             "workers_and_loops_restored", "authority_identical",
             "next_action_restored", "late_events_replayed"]
    stats = {gate: {"true": 0, "observed": 0} for gate in gates}
    duplicate_dispatches = 0
    receipts = 0
    for record in records:
        for receipt in record["receipts"]:
            if receipt.get("kind") != "re_injection":
                continue
            receipts += 1
            for gate in gates:
                if gate in receipt:
                    stats[gate]["observed"] += 1
                    stats[gate]["true"] += 1 if receipt[gate] else 0
            duplicate_dispatches += int(receipt.get("duplicate_dispatches")
                                        or 0)
    return {"re_injection_receipts": receipts,
            "gates": stats, "duplicate_dispatches_total": duplicate_dispatches}


def _volume_totals(records, fields):
    """Per-field output-volume totals over EVERY run. A field some run
    reports as an explicit null (version 2's honest unknown) is UNKNOWN
    for the arm — never summed as zero — exactly as usage_of_arm treats
    an unknown token field; all-integer arms total exactly as before."""
    totals = dict.fromkeys(fields, 0)
    unknown = []
    for record in records:
        for field in fields:
            value = record["output_volume"].get(field)
            if value is None:
                if field not in unknown:
                    unknown.append(field)
            else:
                totals[field] += value
    for field in unknown:
        totals[field] = None
    return totals


def volume_of_arm(records):
    return _volume_totals(records, VOLUME_FIELDS)


def routing_of_arm(records):
    """Routing alone: the bytes that passed through Context Mode and
    RTK. An unknown (null) byte count in any run leaves the arm's
    routing field unknown, never zero."""
    return _volume_totals(records, ("context_mode_bytes", "rtk_bytes"))


def volume_comparison(baseline, candidate):
    """Per-field output-volume comparison; unknown stays unknown with
    no delta — the output-volume mirror of usage_comparison's rule. A
    field either arm leaves unknown (null in any of its runs) is
    unsupported for any difference or saving: its entry names the field
    and carries no number. Returns None when every field is known, so a
    fully-known report stays byte-identical to the version-1 output."""
    unknown_fields = [field for field in VOLUME_FIELDS
                      if baseline[field] is None or candidate[field] is None]
    if not unknown_fields:
        return None
    comparison = {}
    for field in VOLUME_FIELDS:
        if field in unknown_fields:
            comparison[field] = {"unknown": True,
                                 "unknown_fields": [field]}
            continue
        one, two = baseline[field], candidate[field]
        entry = {"unknown": False, "baseline_bytes": one,
                 "candidate_bytes": two, "delta_bytes": two - one}
        if one:
            entry["delta_percent"] = round(100.0 * (two - one) / one, 2)
        comparison[field] = entry
    return comparison


def compaction_of_arm(records):
    """Compaction alone: how often the host compacted and the harness
    re-injected — a different cause than routing, kept in its own section."""
    compactions = reinjections = 0
    for record in records:
        for receipt in record["receipts"]:
            if receipt.get("kind") == "compaction":
                compactions += 1
            elif receipt.get("kind") == "re_injection":
                reinjections += 1
    return {"compaction_receipts": compactions,
            "re_injection_receipts": reinjections}


def latency_of_arm(records):
    totals = {}
    for record in records:
        for field, seconds in record["durations"].items():
            totals[field] = totals.get(field, 0.0) + seconds
    runs = max(1, len(records))
    return {"runs": len(records), "totals_seconds": totals,
            "mean_seconds": {field: round(total / runs, 3)
                             for field, total in totals.items()}}


def match_key(record):
    return json.dumps([record[field] for field in MATCH_FIELDS],
                      sort_keys=True)


def run_id_of(record):
    return str(record.get("run_id", ""))


def unknown_usage_fields(record):
    """The ``actor.field`` names a run reports as unknown — a null (or
    missing) token field inside a PRESENT usage dict. A whole-actor null
    (or an all-null dict) is an unknown actor; claim_blockers treats it
    at actor granularity instead."""
    unknowns = []
    for actor in ACTORS:
        usage = (record.get("usage") or {}).get(actor)
        if not isinstance(usage, dict):
            continue
        if all(usage.get(field) is None for field in TOKEN_FIELDS):
            continue  # an all-null actor is an unknown actor
        for field in TOKEN_FIELDS:
            if usage.get(field) is None:
                unknowns.append(f"{actor}.{field}")
    return unknowns


def actor_reported(record, actor):
    """True when a run reports the actor's usage: a dict carrying at
    least one known token field (a null/absent/all-null usage is an
    unknown actor for that run)."""
    usage = (record.get("usage") or {}).get(actor)
    return isinstance(usage, dict) and any(usage.get(field) is not None
                                           for field in TOKEN_FIELDS)


def claim_blockers(paired_one, paired_two):
    """The reasons the paired runs' token totals cannot support a claim:
    unknown token fields, and actors the arms' paired runs do not report
    symmetrically. An actor counts in a claim only when EVERY paired run
    of BOTH arms reports it; an actor NO paired run of either arm
    reports is excluded from both totals (honest: zero on both sides);
    anything else — known in some paired run of one arm, whole-actor
    unknown in the other's (or in some of its own) — blocks the claim,
    because counting the unknown side as zero would manufacture
    savings."""
    blockers = []
    for record in paired_one + paired_two:
        fields = unknown_usage_fields(record)
        if fields:
            blockers.append(f"{run_id_of(record)} ({', '.join(fields)})")
    for actor in ACTORS:
        unknown_one = [run_id_of(record) for record in paired_one
                       if not actor_reported(record, actor)]
        unknown_two = [run_id_of(record) for record in paired_two
                       if not actor_reported(record, actor)]
        if not unknown_one and not unknown_two:
            continue  # reported by every paired run of both arms
        if (len(unknown_one) == len(paired_one)
                and len(unknown_two) == len(paired_two)):
            continue  # unknown to both arms: excluded from both totals
        where = []
        if unknown_one:
            where.append("baseline runs " + ", ".join(unknown_one))
        if unknown_two:
            where.append("candidate runs " + ", ".join(unknown_two))
        blockers.append(f"{actor} (unknown in " + " and ".join(where) + ")")
    return blockers


def paired_groups(baseline, candidate):
    """The shared workload identities with their paired runs per arm:
    each shared match key pairs exactly min(baseline, candidate) runs per
    arm, chosen deterministically by run id (sorted; the first `count` are
    used). One group per identity: the identity fields, the paired run
    records per arm, and the pairing entry (runs paired and left out) the
    result reports."""
    groups_one, groups_two = {}, {}
    for record in baseline:
        groups_one.setdefault(match_key(record), []).append(record)
    for record in candidate:
        groups_two.setdefault(match_key(record), []).append(record)
    groups = []
    for key in sorted(set(groups_one) & set(groups_two)):
        runs_one = sorted(groups_one[key], key=run_id_of)
        runs_two = sorted(groups_two[key], key=run_id_of)
        count = min(len(runs_one), len(runs_two))
        identity = dict(zip(MATCH_FIELDS, json.loads(key)))
        groups.append({"identity": identity,
                       "baseline": runs_one[:count],
                       "candidate": runs_two[:count],
                       "entry": {"identity": identity, "pairs": count,
                                 "baseline_runs": [run_id_of(r)
                                                   for r in runs_one[:count]],
                                 "candidate_runs": [run_id_of(r)
                                                    for r in runs_two[:count]],
                                 "baseline_left_out": [run_id_of(r)
                                                       for r in runs_one[count:]],
                                 "candidate_left_out": [run_id_of(r)
                                                        for r in runs_two[count:]]}})
    return groups


def pair_matched_runs(baseline, candidate):
    """Pair the two arms' runs per shared workload identity: each shared
    match key pairs exactly min(baseline, candidate) runs per arm, chosen
    deterministically by run id (sorted; the first `count` are used), and
    the pairing records which runs were paired and which left out."""
    groups = paired_groups(baseline, candidate)
    pairing = [group["entry"] for group in groups]
    paired_one = [record for group in groups for record in group["baseline"]]
    paired_two = [record for group in groups for record in group["candidate"]]
    return pairing, paired_one, paired_two


def savings_claim(baseline, candidate):
    """A supported claim is about ONE workload (the 9a review's manager
    decision): it needs at least MIN_REPETITIONS matched PAIRS within a
    single shared workload identity — three pairs summed across mixed
    identities never qualify, and several qualifying workloads hold (a
    claim is about one workload; measure one at a time). Runs pair per
    identity: each shared key pairs exactly min(baseline, candidate) runs
    per arm, chosen deterministically by run id and reported with the
    per-identity pair counts in ``pairing`` — so a run-count difference
    alone can never look like savings. The one qualifying workload is
    named in ``claimed_workload`` and only its paired runs are totaled.
    Unknown usage blocks the claim at every granularity: an unknown token
    field inside a reported actor, or an actor the paired runs report
    asymmetrically — reported by one arm and unknown in the other,
    whether whole-actor or in only some of its runs (see claim_blockers)
    — is never summed as zero."""
    groups = paired_groups(baseline, candidate)
    pairing = [group["entry"] for group in groups]
    pairs = sum(len(group["baseline"]) for group in groups)
    claim = {"status": "insufficient for a claim",
             "reason": (f"a comparative savings claim needs at least "
                        f"{MIN_REPETITIONS} matched pairs in ONE shared "
                        "workload identity — a claim is about one workload, "
                        "never pairs summed across mixed identities — and "
                        "no unknown token usage inside that workload's "
                        "paired runs"),
             "matched_repetitions": {"baseline": pairs, "candidate": pairs},
             "pairing": pairing}
    if not pairing:
        claim["reason"] += "; the two arms share no workload identity at all"
        return claim
    counts = ", ".join(str(group["entry"]["pairs"]) for group in groups)
    qualifying = [group for group in groups
                  if len(group["baseline"]) >= MIN_REPETITIONS]
    if not qualifying:
        claim["reason"] += (f"; pairs per workload identity: {counts} — no "
                            f"workload reached {MIN_REPETITIONS} matched pairs")
        return claim
    if len(qualifying) > 1:
        claim["reason"] += (f"; pairs per workload identity: {counts} — "
                            f"{len(qualifying)} workloads each have at least "
                            f"{MIN_REPETITIONS} matched pairs, and a savings "
                            "claim is about ONE workload: measure one "
                            "workload at a time")
        return claim
    group = qualifying[0]
    runs_one, runs_two = group["baseline"], group["candidate"]
    claim["claimed_workload"] = {"identity": group["identity"],
                                 "pairs": len(runs_one)}
    blockers = claim_blockers(runs_one, runs_two)
    if blockers:
        claim["reason"] += ("; unknown usage in the claimed workload's "
                            "paired runs: " + "; ".join(blockers))
        return claim
    total_one = sum(known_tokens(record) for record in runs_one)
    total_two = sum(known_tokens(record) for record in runs_two)
    claim["status"] = "supported"
    claim["reason"] = (f"{len(runs_one)} matched pairs in one workload "
                       f"identity (objective {group['identity']['objective']!r}); "
                       "other workloads and unpaired runs left out "
                       "(see pairing and claimed_workload)")
    claim["total_tokens"] = {"baseline": total_one, "candidate": total_two}
    claim["delta_tokens"] = total_two - total_one
    if total_one:
        claim["delta_percent"] = round(
            100.0 * (total_two - total_one) / total_one, 2)
    return claim


def known_tokens(record):
    """Total tokens of one run's reported actors. Called only on the
    claimed workload's paired runs after claim_blockers found nothing:
    every actor is then either reported by every paired run of both arms
    (counted) or reported by none (zero on BOTH sides — outside the
    claim's scope, never counted as savings)."""
    total = 0
    for actor in ACTORS:
        usage = (record.get("usage") or {}).get(actor)
        if isinstance(usage, dict):
            total += sum(value for field, value in usage.items()
                         if value is not None)
    return total


def compare(baseline_records, candidate_records):
    usage_one = usage_of_arm(baseline_records)
    usage_two = usage_of_arm(candidate_records)
    volume_one, volume_two = volume_of_arm(baseline_records), \
        volume_of_arm(candidate_records)
    output_volume = {"baseline": volume_one, "candidate": volume_two}
    volume_delta = volume_comparison(volume_one, volume_two)
    if volume_delta is not None:
        # present only when some field is unknown: a fully-known report
        # stays byte-identical to the version-1 output
        output_volume["comparison"] = volume_delta
    return {
        "schema_version": SCHEMA_VERSION,
        "tool": "tests/context_test/measure.py",
        "arms": {"baseline": arm_summary(baseline_records),
                 "candidate": arm_summary(candidate_records)},
        "quality": {"baseline": quality_of_arm(baseline_records),
                    "candidate": quality_of_arm(candidate_records)},
        "recovery": {"baseline": recovery_of_arm(baseline_records),
                     "candidate": recovery_of_arm(candidate_records)},
        "usage": {"baseline": usage_one, "candidate": usage_two,
                  "comparison": usage_comparison(usage_one, usage_two)},
        "output_volume": output_volume,
        "routing": {"baseline": routing_of_arm(baseline_records),
                    "candidate": routing_of_arm(candidate_records)},
        "compaction": {"baseline": compaction_of_arm(baseline_records),
                       "candidate": compaction_of_arm(candidate_records)},
        "latency": {"baseline": latency_of_arm(baseline_records),
                    "candidate": latency_of_arm(candidate_records)},
        "savings_claim": savings_claim(baseline_records, candidate_records),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compare two arms of memory-context optimization runs "
                    "from their versioned run manifests.")
    parser.add_argument("baseline", help="arm directory of run manifests "
                                         "(or one JSON manifest/list file)")
    parser.add_argument("candidate", help="arm directory of run manifests "
                                          "(or one JSON manifest/list file)")
    parser.add_argument("--output", required=True,
                        help="path of the result JSON to write")
    args = parser.parse_args(argv)
    try:
        baseline = load_arm(args.baseline)
        candidate = load_arm(args.candidate)
        result = compare(baseline, candidate)
    except ManifestError as exc:
        print(f"measure: {exc}", file=sys.stderr)
        return 2
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    output = Path(args.output)
    if output.parent != Path(""):
        output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(payload, encoding="utf-8")
    claim = result["savings_claim"]
    print(f"{output}: {result['arms']['baseline']['runs']} baseline / "
          f"{result['arms']['candidate']['runs']} candidate runs; savings "
          f"claim: {claim['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
