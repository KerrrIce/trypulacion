"""Stage 5 Task 5: the compaction-pressure policy adapted from ECC
strategic-compact.

The policy only decides WHEN to recommend a native compaction to the manager:
context size, the host's own capacity or native auto-compact threshold and the
subscription quota stay separate, a percentage is computed only from a
reliable host-provided limit (never a model-window guess, never byte counts),
and a recommendation fires only at a phase boundary. Native compaction stays
primary and Task 4's `restore` re-injects authoritative state after it; this
task never compacts, never summarizes and never calls a model.

Everything here runs over synthetic fixtures written into temporary
directories: no transcript under ~/.codex or ~/.claude is ever read, and the
hook half runs the real standalone script exactly as the hosts do
(/usr/bin/python3 -I, scratch checkout layout, temporary HOME).
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import cli
from agent_harness import context
from agent_harness.config import Config
from tests.profile_fixtures import LegacyConfig
from agent_harness.context import ContextStore
from agent_harness.folder import Folder
from agent_harness.graph import repository_identity
from agent_harness.store import Store
from tests.context_test import hook_env
from test_worker import FolderTestCase, git

try:  # Task 5 adds the module; keep the import failure readable at RED
    from agent_harness import context_policy, host_context, restore
except ImportError as missing:  # pragma: no cover - the RED state only
    context_policy = restore = missing

REPO = Path(__file__).resolve().parents[1]
#: The interpreter the hosts run installed hooks under (the spec's rule:
#: /usr/bin/python3 -I when present, else the qualified interpreter).
HOOK_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
HOOK_SOURCE = REPO / "skills" / "trypulacion" / "bin" / "trypulacion-hook"


def identity(host="claude", host_session_id="hs-1", worktree="/w", **extra):
    return {"host": host, "host_session_id": host_session_id,
            "repository_id": "r-synth", "worktree": worktree, "branch": "main",
            "head": "b" * 40, "profile_hash": "p" * 16, "job_id": None,
            "owner_generation": 0, **extra}


def known_usage(context_tokens=160000, capacity=200000,
                source="codex:model_context_window"):
    """A usage record with a reliable host-provided capacity."""
    return {"context_tokens": context_tokens,
            "capacity_tokens": {"tokens": capacity, "source": source} if capacity else None,
            "compact_threshold_tokens": None}


def stage_boundary(event_id="sess1:stage_accepted:job-1:1", kind="stage_accepted"):
    return {"event_id": event_id, "kind": kind, "via": "accepted implementation stage"}


# -- the pure policy ---------------------------------------------------------

class EvaluateTests(unittest.TestCase):
    def test_known_budget_recommends_compaction_at_eighty_percent(self):
        result = context_policy.evaluate(known_usage(), {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "compact")
        self.assertEqual(result["boundary_event_id"], "sess1:stage_accepted:job-1:1")
        self.assertEqual(result["measurement_source"], "codex:model_context_window")
        self.assertIn("phase boundary", result["reason"])
        self.assertIn("80.0%", result["reason"])
        # Exactly the plan's four fields, nothing else.
        self.assertEqual(set(result), {"action", "reason", "measurement_source",
                                       "boundary_event_id"})
        # Below the threshold the same inputs recommend nothing.
        result = context_policy.evaluate(known_usage(context_tokens=159000),
                                         {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "none")

    def test_unknown_capacity_never_guesses_a_percentage(self):
        usage = known_usage(capacity=None)
        result = context_policy.evaluate(usage, {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["measurement_source"], "unavailable")
        self.assertIn("unknown", result["reason"])
        self.assertNotRegex(result["reason"], r"\d+%")
        # The pressure line refuses to invent a percentage, too.
        self.assertIsNone(context_policy.pressure_line(usage))

    def test_tool_wait_is_not_host_idle(self):
        # A manager actively waiting on a worker call is not an idle host
        # turn, and waiting is never a phase boundary: pressure alone — even
        # far above the threshold — recommends nothing.
        result = context_policy.evaluate(known_usage(context_tokens=190000),
                                         {"boundaries": [], "manager_wait_active": True},
                                         None)
        self.assertEqual(result["action"], "none")
        self.assertIsNone(result["boundary_event_id"])
        self.assertIn("no phase boundary", result["reason"])
        self.assertIn("not an idle host turn", result["reason"])

    def test_repeated_boundary_deduplicates_request(self):
        boundary = stage_boundary()
        first = context_policy.evaluate(known_usage(), {"boundaries": [boundary]}, None)
        self.assertEqual(first["action"], "compact")
        again = context_policy.evaluate(
            known_usage(), {"boundaries": [boundary],
                            "already_recommended": [boundary["event_id"]]}, None)
        self.assertEqual(again["action"], "none")
        self.assertIn("already recommended", again["reason"])
        self.assertEqual(again["boundary_event_id"], boundary["event_id"])

    def test_pending_approval_defers_compaction_recommendation(self):
        result = context_policy.evaluate(
            known_usage(), {"boundaries": [stage_boundary()],
                            "pending_approvals": 1}, None)
        self.assertEqual(result["action"], "hold")
        self.assertIn("approval is pending", result["reason"])
        # An unanswered user request since the last acceptance holds, too
        # (Task 4's unresolved_user_requests rule).
        result = context_policy.evaluate(
            known_usage(), {"boundaries": [stage_boundary()],
                            "unresolved_user_requests": [{"seq": 3}]}, None)
        self.assertEqual(result["action"], "hold")
        self.assertIn("user request", result["reason"])

    def test_subscription_quota_never_changes_the_decision(self):
        activity = {"boundaries": [stage_boundary()]}
        without = context_policy.evaluate(known_usage(), activity, None)
        # A five-hour-style quota, drained or fresh, is not context pressure.
        for quota in ({"used_percent": 100, "reset_at": "2026-11-08"},
                      {"used_percent": 0}, None):
            with_quota = context_policy.evaluate({**known_usage(), "quota": quota},
                                                 activity, None)
            self.assertEqual(with_quota, without)

    def test_missing_telemetry_is_unknown_not_zero(self):
        for usage in ({}, None, {"capacity_tokens": {"tokens": 200000,
                                                     "source": "codex:model_context_window"}}):
            result = context_policy.evaluate(usage, {"boundaries": [stage_boundary()]}, None)
            self.assertEqual(result["action"], "none")
            self.assertEqual(result["measurement_source"], "unavailable")
            self.assertIn("unknown", result["reason"])

    def test_large_tool_output_counts_only_through_host_usage(self):
        # A sudden large tool output raises the measured context size only
        # when the host's own usage telemetry says so; byte counting of
        # artifacts or tool output never produces a pressure estimate.
        usage = {"tool_output_bytes": 5_000_000, "artifact_bytes": 9_000_000}
        result = context_policy.evaluate(usage, {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "none")
        self.assertEqual(result["measurement_source"], "unavailable")
        self.assertIn("unknown", result["reason"])
        # The host's number — however it grew — is the only measurement.
        result = context_policy.evaluate(
            {"context_tokens": 500_000,
             "capacity_tokens": {"tokens": 600_000, "source": "codex:model_context_window"}},
            {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "compact")

    def test_running_detached_worker_does_not_block_the_recommendation(self):
        result = context_policy.evaluate(
            known_usage(), {"boundaries": [stage_boundary()],
                            "worker_running_detached": True}, None)
        self.assertEqual(result["action"], "compact")
        self.assertIn("detached", result["reason"])

    def test_explicit_request_compacts_even_without_a_measurement(self):
        boundary = {"event_id": "sess1:user_message:u9", "kind": "explicit_request",
                    "via": "explicit compaction request"}
        result = context_policy.evaluate(known_usage(capacity=None),
                                         {"boundaries": [boundary]}, None)
        self.assertEqual(result["action"], "compact")
        self.assertEqual(result["measurement_source"], "explicit_request")
        self.assertEqual(result["boundary_event_id"], boundary["event_id"])

    def test_the_earlier_native_compact_budget_wins_over_capacity(self):
        usage = {"context_tokens": 200_000,
                 "capacity_tokens": {"tokens": 400_000,
                                     "source": "codex:model_context_window"},
                 "compact_threshold_tokens": {"tokens": 240_000,
                                              "source": "host:auto_compact_budget"}}
        result = context_policy.evaluate(usage, {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "compact")
        # 200k is 50% of the model capacity but 83% of the earlier native
        # budget: the budget's source is the measurement.
        self.assertEqual(result["measurement_source"], "host:auto_compact_budget")
        below = {**usage, "context_tokens": 190_000}  # 79% of the budget
        self.assertEqual(context_policy.evaluate(below,
                                                 {"boundaries": [stage_boundary()]},
                                                 None)["action"], "none")

    def test_policy_threshold_is_configurable(self):
        activity = {"boundaries": [stage_boundary()]}
        self.assertEqual(context_policy.evaluate(known_usage(context_tokens=120000),
                                                 activity, {"threshold": 0.5})["action"],
                         "compact")
        self.assertEqual(context_policy.evaluate(known_usage(context_tokens=120000),
                                                 activity, None)["action"], "none")

    def test_pressure_percentage_never_rounds_up_to_the_threshold(self):
        # Task 5 review carry-over: 159,999/200,000 is 79.9995%, strictly
        # below the 0.80 threshold — the displayed percentage must never
        # round up to 80% and claim the boundary was reached.
        usage = known_usage(context_tokens=159999)
        result = context_policy.evaluate(usage, {"boundaries": [stage_boundary()]}, None)
        self.assertEqual(result["action"], "none")
        self.assertIn("79.9%", result["reason"])
        self.assertNotIn("80.0%", result["reason"])
        self.assertEqual(context_policy.pressure_line(usage),
                         "159999/200000 (79.9%, codex:model_context_window)")

    def test_explicit_request_requires_a_standalone_compact_token(self):
        # Task 5 review carry-over: '/compact' must be a standalone token or
        # line, not a substring — a message merely MENTIONING it (or denying
        # it) is not an explicit compaction request.
        def boundary(text):
            return context_policy._boundary_of(
                self.store if hasattr(self, "store") else None,
                {"kind": "user_message", "event_id": "e:" + text[:12], "authority": True,
                 "payload": {"text": text}})
        self.assertEqual(context_policy._boundary_of(None, {
            "kind": "user_message", "event_id": "e1", "authority": True,
            "payload": {"text": "please /compact now"}})["kind"], "explicit_request")
        self.assertEqual(context_policy._boundary_of(None, {
            "kind": "user_message", "event_id": "e2", "authority": True,
            "payload": {"text": "please /compact"}})["kind"], "explicit_request")
        self.assertEqual(context_policy._boundary_of(None, {
            "kind": "user_message", "event_id": "e3", "authority": True,
            "payload": {"text": "/compact"}})["kind"], "explicit_request")
        for text in ("see also https://example/compact-ish docs",
                     "re/compact the database",
                     "/compacted everything last night",
                     "run ./x/compact-tool please"):
            self.assertIsNone(context_policy._boundary_of(None, {
                "kind": "user_message", "event_id": "e:" + text[:10], "authority": True,
                "payload": {"text": text}}), text)


# -- the host usage adapters (synthetic fixtures only) ----------------------

def write_jsonl(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records),
                    encoding="utf-8")
    return path


def codex_token_count(total, last=None, window=None):
    info = {"total_token_usage": total, "last_token_usage": last or {}}
    if window is not None:
        info["model_context_window"] = window
    return {"timestamp": "2026-11-07T10:00:00.000Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": info}}


def claude_assistant(uuid, usage=None, text="working on it"):
    record = {"timestamp": "2026-11-07T10:00:00.000Z", "type": "assistant",
              "uuid": uuid, "isSidechain": False,
              "message": {"role": "assistant", "model": "claude-sonnet-4-5",
                          "content": [{"type": "text", "text": text}]}}
    if usage is not None:
        record["message"]["usage"] = usage
    return record


class AdapterTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()


class CodexUsageAdapterTests(AdapterTestCase):
    def test_context_size_and_capacity_from_the_last_token_count_event(self):
        source = write_jsonl(self.dir / "rollout.jsonl", [
            {"timestamp": "2026-11-07T10:00:00.000Z", "type": "turn_context",
             "payload": {"model": "gpt-6.1-terra", "effort": "high"}},
            codex_token_count({"input_tokens": 1000, "cached_input_tokens": 900,
                               "cache_write_input_tokens": 0, "output_tokens": 100,
                               "total_tokens": 2000}, window=475000),
            codex_token_count(total={"input_tokens": 9999, "cached_input_tokens": 1,
                                     "output_tokens": 5},
                              last={"input_tokens": 150000, "cached_input_tokens": 100000,
                                    "cache_write_input_tokens": 5000,
                                    "output_tokens": 2000}),
        ])
        usage = host_context.usage_from_transcript("codex", source)
        # The LAST turn's usage wins; capacity is the host's own window.
        self.assertEqual(usage["context_tokens"], 255000)
        self.assertEqual(usage["capacity_tokens"],
                         {"tokens": 475000, "source": "codex:model_context_window"})
        self.assertIsNone(usage["compact_threshold_tokens"])

    def test_single_turn_rollout_falls_back_to_the_total_usage(self):
        # The shape the token_test fixtures record: last_token_usage is empty
        # and only the cumulative total carries numbers.
        source = write_jsonl(self.dir / "rollout.jsonl", [
            codex_token_count({"input_tokens": 1000, "cached_input_tokens": 900,
                               "cache_write_input_tokens": 0, "output_tokens": 100,
                               "total_tokens": 2000}, window=475000)])
        usage = host_context.usage_from_transcript("codex", source)
        self.assertEqual(usage["context_tokens"], 1900)

    def test_missing_window_leaves_capacity_unknown(self):
        source = write_jsonl(self.dir / "rollout.jsonl", [
            codex_token_count({"input_tokens": 1000, "cached_input_tokens": 0,
                               "output_tokens": 10})])
        usage = host_context.usage_from_transcript("codex", source)
        self.assertEqual(usage["context_tokens"], 1000)
        self.assertIsNone(usage["capacity_tokens"])

    def test_no_token_count_events_is_no_measurement(self):
        source = write_jsonl(self.dir / "rollout.jsonl", [
            {"type": "turn_context", "payload": {"model": "gpt-6.1-terra",
                                                 "effort": "high"}}])
        self.assertIsNone(host_context.usage_from_transcript("codex", source))

    def test_large_tool_output_grows_context_only_through_host_numbers(self):
        # A huge tool output line is never measured in bytes: the context
        # size is exactly what the next token_count event reports.
        source = write_jsonl(self.dir / "rollout.jsonl", [
            {"type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "c1",
                "output": "x" * 1_000_000}},
            codex_token_count({"input_tokens": 3000, "cached_input_tokens": 700,
                               "cache_write_input_tokens": 0, "output_tokens": 100}),
        ])
        usage = host_context.usage_from_transcript("codex", source)
        self.assertEqual(usage["context_tokens"], 3700)
        self.assertNotIn("x" * 100, json.dumps(usage))


class ClaudeUsageAdapterTests(AdapterTestCase):
    def test_context_size_is_the_latest_assistant_usage_sum(self):
        source = write_jsonl(self.dir / "session.jsonl", [
            claude_assistant("syn-1", {"input_tokens": 5000,
                                       "cache_read_input_tokens": 90000,
                                       "cache_creation_input_tokens": 5000,
                                       "output_tokens": 1000}),
            claude_assistant("syn-2", {"input_tokens": 4000,
                                       "cache_read_input_tokens": 96000,
                                       "cache_creation_input_tokens": 4000,
                                       "output_tokens": 900}),
        ])
        usage = host_context.usage_from_transcript("claude", source)
        # input + cache read + cache creation of the LATEST assistant message.
        self.assertEqual(usage["context_tokens"], 104000)
        self.assertIsNone(usage["capacity_tokens"])

    def test_capacity_stays_unknown_for_claude(self):
        # Verified offline from the installed Claude Code: neither the
        # transcript nor any hook payload the harness consumes carries a
        # context-window or auto-compact limit, so Claude pressure is never
        # a percentage (the module documents this as a constant).
        self.assertIn("statusline", host_context.CLAUDE_CAPACITY_NOTE)
        source = write_jsonl(self.dir / "session.jsonl", [
            claude_assistant("syn-1", {"input_tokens": 5000,
                                       "cache_read_input_tokens": 90000,
                                       "cache_creation_input_tokens": 5000,
                                       "output_tokens": 1000})])
        usage = host_context.usage_from_transcript("claude", source)
        self.assertIsNone(usage["capacity_tokens"])

    def test_sidechain_and_usageless_messages_are_skipped(self):
        sidechain = {**claude_assistant("syn-side", {"input_tokens": 999999,
                                                     "cache_read_input_tokens": 0,
                                                     "cache_creation_input_tokens": 0,
                                                     "output_tokens": 0}),
                     "isSidechain": True}
        source = write_jsonl(self.dir / "session.jsonl", [
            sidechain,
            claude_assistant("syn-plain"),  # an assistant message without usage
            claude_assistant("syn-1", {"input_tokens": 100,
                                       "cache_read_input_tokens": 0,
                                       "cache_creation_input_tokens": 50,
                                       "output_tokens": 10})])
        usage = host_context.usage_from_transcript("claude", source)
        self.assertEqual(usage["context_tokens"], 150)


# -- the controller side: sessions, events, the advice file ------------------

class PolicyTestCase(FolderTestCase):
    """A real repo, its runtime store, an enrolled session for the repo."""

    def setUp(self):
        super().setUp()
        self.runtime = self.root / "runtime"
        self.store = Store(self.runtime)
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        self.session = self.contexts.open_session(
            identity(worktree=str(self.repo), repository_id=str(self.repo)))
        self.sid = self.session["session_id"]

    def record_usage(self, **usage):
        # Stored under the redaction-safe payload names (the context store
        # redacts any "token"-named key), exactly as `events import` does.
        payload = context_policy.usage_payload(usage)
        return self.contexts.append_event(self.sid, {
            "kind": "host_usage", "event_id": f"{self.sid}:host_usage:{time.time()}",
            "source": "codex", "authority": False, "payload": payload})

    def stage_accepted(self, subject="job-1:1"):
        return context.controller_event(self.store, "stage_accepted", subject=subject,
                                        job_id="job-1",
                                        payload={"job_id": "job-1", "stage": 1,
                                                 "stages": 2})

    def advice(self):
        path = context_policy.advice_path(self.store, self.sid)
        return json.loads(path.read_text()) if path.exists() else None


class AdviceFlowTests(PolicyTestCase):
    def test_boundary_event_writes_the_advice_file_once_per_boundary(self):
        self.record_usage(**known_usage())
        self.stage_accepted()
        advice = self.advice()
        self.assertIsNotNone(advice, "a compact decision writes advice.json")
        self.assertEqual(advice["action"], "compact")
        self.assertTrue(advice["boundary_event_id"])
        self.assertLessEqual(len(advice["reminder"].encode("utf-8")), 600)
        for phrase in ("pressure", "phase boundary", "save and verify",
                       "re-inject"):
            self.assertIn(phrase, advice["reminder"].lower())
        self.assertIn("/compact", advice["reminder"])
        # The last recommended boundary persists (meta, like other context state).
        meta = self.store.meta(f"context_advised:{self.sid}")
        self.assertEqual(meta["boundary_event_id"], advice["boundary_event_id"])
        # A replayed identical controller event deduplicates: the advice file
        # is not rewritten.
        before = json.dumps(self.advice(), sort_keys=True)
        self.stage_accepted()
        self.assertEqual(json.dumps(self.advice(), sort_keys=True), before)
        # A NEW boundary at still-high pressure writes new advice.
        self.stage_accepted("job-1:2")
        after = self.advice()
        self.assertNotEqual(after["boundary_event_id"], advice["boundary_event_id"])
        self.assertEqual(after["action"], "compact")

    def test_pending_approval_holds_instead_of_recommending(self):
        self.store.add_approval("job-1", "install", {"binary": "ripgrep"},
                                "the user asked for ripgrep")
        self.record_usage(**known_usage())
        self.stage_accepted()
        advice = self.advice()
        self.assertEqual(advice["action"], "hold")
        self.assertIn("approval", advice["reminder"].lower())

    def test_unanswered_user_request_holds(self):
        self.record_usage(**known_usage())
        self.stage_accepted()
        # A user message after the acceptance is unanswered: the next
        # boundary recommendation holds until it is answered.
        self.contexts.append_event(self.sid, {
            "kind": "user_message", "event_id": f"{self.sid}:user:late",
            "source": "claude", "authority": True,
            "payload": {"text": "also check the retry timing", "direct": True}})
        self.stage_accepted("job-1:2")
        self.assertEqual(self.advice()["action"], "hold")

    def test_below_threshold_or_without_boundary_writes_nothing(self):
        self.record_usage(**known_usage(context_tokens=100000))
        self.stage_accepted()
        self.assertIsNone(self.advice())
        self.assertIsNone(self.store.meta(f"context_advised:{self.sid}"))
        # High pressure in a session with NO boundary event at all: the
        # newest unrecommended boundary is the candidate, and there is none.
        context.controller_event(self.store, "worker_call_started",
                                 subject="probe1", payload={"call_id": "probe1"})
        self.assertIsNone(self.advice())

    def test_advise_records_a_capture_failure_instead_of_swallowing_it(self):
        # Task 5 review carry-over: advise() never raises, but an unexpected
        # exception inside it is now recorded (stage policy_advise) instead of
        # silently returning None.
        self.record_usage(**known_usage())
        self.stage_accepted()
        with mock.patch.object(context_policy, "evaluate", side_effect=RuntimeError("boom")):
            self.assertIsNone(context_policy.advise(self.store, self.sid))
        kind, data = self.store.db.execute(
            "SELECT kind, data FROM events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(kind, "context_capture_failed")
        self.assertEqual(json.loads(data).get("stage"), "policy_advise")
        self.assertIn("boom", json.loads(data).get("error", ""))
        # The recording itself never raises either.
        with mock.patch.object(self.store, "event", side_effect=sqlite3.Error("gone")):
            with mock.patch.object(context_policy, "evaluate", side_effect=RuntimeError("x")):
                self.assertIsNone(context_policy.advise(self.store, self.sid))

    def test_loop_passed_review_accepted_and_plan_approved_are_boundaries(self):
        self.record_usage(**known_usage())
        for kind, payload, subject in (
                ("loop_ended", {"loop_id": "loop1", "state": "passed"}, "loop1"),
                ("review_finished", {"call_id": "rev1", "spec_verdict": "pass"},
                 "rev1")):
            with self.subTest(kind=kind):
                context.controller_event(self.store, kind, subject=subject,
                                         payload=payload)
                advice = self.advice()
                self.assertIsNotNone(advice, f"{kind} is a phase boundary")
                self.assertEqual(advice["action"], "compact")
                # consumed: the next non-boundary event keeps it (dedup)
                context.controller_event(self.store, "pause", subject="job-1",
                                         payload={"status": "paused_review"})
        # An approved planning (spec) approval is a boundary; a denied one
        # or a failed loop is not.
        self.store.add_approval("job-1", "spec", {}, "plan review")
        approval = self.store.approvals()[-1]
        self.store.decide_approval(approval["id"], "approved")
        self.assertEqual(self.advice()["action"], "compact")

    def test_failed_loop_and_denied_approval_are_not_boundaries(self):
        self.record_usage(**known_usage())
        context.controller_event(self.store, "loop_ended", subject="loop2",
                                 payload={"loop_id": "loop2", "state": "needs_manager"})
        self.assertIsNone(self.advice())
        context.controller_event(self.store, "review_finished", subject="rev2",
                                 payload={"call_id": "rev2", "spec_verdict": "fail"})
        self.assertIsNone(self.advice())

    def test_explicit_compact_request_in_a_user_message_is_a_boundary(self):
        self.record_usage(**known_usage(capacity=None))
        self.contexts.append_event(self.sid, {
            "kind": "user_message", "event_id": f"{self.sid}:user:compact",
            "source": "claude", "authority": True,
            "payload": {"text": "please /compact before the next stage", "direct": True}})
        context.controller_event(self.store, "pause", subject="job-1",
                                 payload={"status": "paused_review"})
        advice = self.advice()
        self.assertIsNotNone(advice)
        self.assertEqual(advice["action"], "compact")

    def test_policy_threshold_comes_from_the_profile_config(self):
        # The profile beside the runtime names a stricter threshold.
        config = self.runtime.parent / "config.json"
        config.write_text(json.dumps({"context_policy": {"threshold": 0.5}}))
        self.record_usage(**known_usage(context_tokens=120000))  # 60%
        self.stage_accepted()
        self.assertEqual(self.advice()["action"], "compact")
        first = self.advice()
        # A higher threshold suppresses the next boundary's advice: 60% is
        # below 90%, so nothing new is written and the last advice stands.
        config.write_text(json.dumps({"context_policy": {"threshold": 0.9}}))
        self.stage_accepted("job-1:2")
        self.assertEqual(json.dumps(self.advice(), sort_keys=True),
                         json.dumps(first, sort_keys=True))
        # Without a profile the default 80% applies: 60% stays below it.
        config.unlink()
        self.record_usage(**known_usage(context_tokens=120000))
        self.stage_accepted("job-1:3")
        self.assertEqual(json.dumps(self.advice(), sort_keys=True),
                         json.dumps(first, sort_keys=True))
        # 80% under the default policy recommends again at a fresh boundary.
        self.record_usage(**known_usage())
        self.stage_accepted("job-1:4")
        self.assertEqual(self.advice()["boundary_event_id"],
                         f"{self.sid}:stage_accepted:job-1:4")


# -- the CLI surface ---------------------------------------------------------

class CliPressureTests(FolderTestCase):
    """`interactive session status` prints the context pressure line."""

    def setUp(self):
        super().setUp()
        self.home = self.root / "profile"
        self.home.mkdir()
        LegacyConfig(profile="manager", pi_bin=str(self.root / "unused-pi"),
               scratch_dir=str(self.root / "scratch")).save(self.home / "config.json")
        self.runtime = self.home / ".runtime"
        self.store = Store(self.runtime)
        self.addCleanup(self.store.db.close)
        self.contexts = ContextStore(self.store)
        self.session = self.contexts.open_session(identity(
            host_session_id="hs-cli", worktree=str(self.repo),
            repository_id=repository_identity(Folder(self.repo)),
            profile_hash=hashlib.sha256(
                (self.home / "config.json").read_bytes()).hexdigest()))
        self.sid = self.session["session_id"]

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with mock.patch.dict(os.environ,
                                 {key: "" for key in context.IDENTITY_ENV_KEYS},
                                 clear=False), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    cli.main(["--home", str(self.home), *argv])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    def status(self):
        code, out, err = self.run_cli("interactive", "session", "status")
        self.assertEqual(code, 0)
        return json.loads(out), err

    def record_usage(self, **usage):
        payload = context_policy.usage_payload(usage)
        self.contexts.append_event(self.sid, {
            "kind": "host_usage", "event_id": f"{self.sid}:host_usage:{time.time()}",
            "source": "codex", "authority": False, "payload": payload})

    def test_known_capacity_prints_used_over_capacity_with_the_source(self):
        self.record_usage(**known_usage(context_tokens=160000, capacity=200000))
        status, err = self.status()
        self.assertIn("context pressure: 160000/200000 (80.0%, codex:model_context_window)",
                      err)
        self.assertIn("policy decision: none", err)
        self.assertEqual(status["context_pressure"]["decision"]["action"], "none")
        self.assertEqual(status["context_pressure"]["usage"]["context_tokens"], 160000)

    def test_unknown_capacity_prints_unknown_with_the_reason(self):
        self.record_usage(**known_usage(capacity=None))
        status, err = self.status()
        self.assertIn("context pressure: unknown", err)
        self.assertIn("policy decision: none", err)
        self.assertEqual(status["context_pressure"]["decision"]["measurement_source"],
                         "unavailable")

    def test_without_telemetry_the_reason_names_it(self):
        status, err = self.status()
        self.assertIn("context pressure: unknown", err)
        self.assertIn("no host usage telemetry", err)

    def test_the_decision_follows_the_boundary(self):
        self.record_usage(**known_usage())
        context.controller_event(self.store, "stage_accepted", subject="job-1:1",
                                 job_id="job-1", payload={"job_id": "job-1", "stage": 1,
                                                          "stages": 2})
        status, err = self.status()
        # The controller path already recommended at that boundary, so the
        # standing decision is none with the dedup reason naming it.
        self.assertIn("policy decision: none", err)
        self.assertIn("already recommended", err)
        advice = json.loads((self.runtime / "context" / "state" / self.sid
                             / "advice.json").read_text())
        self.assertEqual(advice["action"], "compact")

    def test_events_import_emits_one_bounded_host_usage_event(self):
        code, out, err = self.run_cli("interactive", "session", "start", "--host",
                                      "claude", "--host-session-id", "hs-cli",
                                      "--folder", str(self.repo))
        self.assertEqual((code, err), (0, ""), err)
        source = write_jsonl(self.root / "rollout.jsonl", [
            codex_token_count({"input_tokens": 1000, "cached_input_tokens": 900,
                               "cache_write_input_tokens": 0, "output_tokens": 100},
                              window=475000),
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                  "content": [{"type": "input_text",
                                                               "text": "hi"}]}}])
        code, out, err = self.run_cli("interactive", "events", "import", "--host",
                                      "codex", "--source", str(source))
        self.assertEqual((code, err), (0, ""), err)
        imported = json.loads(out)
        self.assertEqual(imported["usage"]["context_tokens"], 1900)
        events = self.contexts.events_after(self.sid, 0, 50)
        usage_events = [event for event in events if event["kind"] == "host_usage"]
        self.assertEqual(len(usage_events), 1)
        payload = usage_events[0]["payload"]
        # Numbers and their sources only, under the redaction-safe names.
        self.assertEqual(set(payload), set(context_policy.USAGE_PAYLOAD_KEYS))
        self.assertEqual(payload["capacity_limit"],
                         {"limit": 475000, "source": "codex:model_context_window"})
        self.assertIs(usage_events[0]["authority"], False)
        # Re-importing the same range is idempotent.
        code, out, err = self.run_cli("interactive", "events", "import", "--host",
                                      "codex", "--source", str(source))
        self.assertEqual(code, 0)
        events = self.contexts.events_after(self.sid, 0, 50)
        self.assertEqual(len([e for e in events if e["kind"] == "host_usage"]), 1)


# -- the hook delivers the reminder once, bounded, stdlib-only ---------------

class HookAdviceTests(unittest.TestCase):
    """The standalone hook on UserPromptSubmit, run exactly as the hosts do."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        bin_dir = self.root / "checkout" / "skills" / "trypulacion" / "bin"
        bin_dir.mkdir(parents=True)
        self.script = bin_dir / "trypulacion-hook"
        shutil.copy2(HOOK_SOURCE, self.script)
        self.runtime = self.root / "checkout" / "manager" / ".runtime"
        self.runtime.mkdir(parents=True)
        (self.runtime.parent / "config.json").write_text("{}\n")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "README.md").write_text("synthetic\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")
        (self.repo / ".trypulacion").mkdir()
        self.home = self.root / "hookhome"
        self.home.mkdir()
        self.sid = "advised00001"

    def enroll(self, host="claude"):
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        marker = self.runtime / "context" / "enrolled" / f"{key}.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"session_id": self.sid, "host": host,
                                      "host_session_id": "hs-9",
                                      "worktree": str(self.repo)}))

    def write_advice(self, boundary, reminder=None, action="compact"):
        reminder = reminder or (
            "Context pressure: 160000/200000 (80%, codex:model_context_window). "
            "This is a phase boundary — a good moment for a native /compact. "
            "Save and verify first: stage or commit pending work and run the "
            "stage checks. After /compact the harness re-injects authoritative "
            "state (the injected block, or `trypulacion interactive state`, "
            "wins over the compacted summary).")
        path = self.runtime / "context" / "state" / self.sid / "advice.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": 1, "boundary_event_id": boundary,
                                    "action": action, "reminder": reminder}))
        return path

    def spool(self):
        return self.runtime / "context" / "spool" / f"{self.sid}.jsonl"

    def run_hook(self, host, event, payload):
        started = time.monotonic()
        proc = subprocess.run(
            [HOOK_PYTHON, "-I", str(self.script), "--host", host, event],
            input=json.dumps(payload), text=True, capture_output=True, timeout=60,
            cwd=str(self.root), env=hook_env(self.home))
        return proc, time.monotonic() - started

    def test_reminder_delivered_exactly_once_per_boundary(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                self.enroll(host)
                boundary = f"{self.sid}:stage_accepted:job-1:1"
                self.write_advice(boundary)
                proc, seconds = self.run_hook(host, "UserPromptSubmit",
                                              {"cwd": str(self.repo), "prompt": "next"})
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                self.assertLess(seconds, 5.0)
                lines = [line for line in proc.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 1, "exactly one JSON object")
                hook = json.loads(lines[0])["hookSpecificOutput"]
                self.assertEqual(hook["hookEventName"], "UserPromptSubmit")
                reminder = hook["additionalContext"]
                self.assertTrue(reminder)
                self.assertLessEqual(len(reminder.encode("utf-8")), 600)
                self.assertIn("phase boundary", reminder)
                # The spool gained the prompt line and ONE advice_shown line.
                rows = [json.loads(line) for line in self.spool().read_text().splitlines()]
                shown = [row for row in rows if row["record"] == "advice_shown"]
                self.assertEqual(len(shown), 1)
                self.assertEqual(shown[0]["boundary_event_id"], boundary)
                self.assertEqual(shown[0]["session_id"], self.sid)
                self.assertEqual(shown[0]["host"], host)
                # A second event delivers nothing: one reminder per boundary.
                proc, _ = self.run_hook(host, "UserPromptSubmit",
                                        {"cwd": str(self.repo), "prompt": "again"})
                self.assertEqual((proc.returncode, proc.stderr, proc.stdout), (0, "", ""))
                rows = [json.loads(line) for line in self.spool().read_text().splitlines()]
                self.assertEqual(len([r for r in rows if r["record"] == "advice_shown"]), 1)
                # A NEW boundary delivers exactly once again.
                self.write_advice(f"{self.sid}:stage_accepted:job-1:2")
                proc, _ = self.run_hook(host, "UserPromptSubmit",
                                        {"cwd": str(self.repo), "prompt": "more"})
                self.assertEqual(proc.returncode, 0)
                hook = json.loads(proc.stdout)["hookSpecificOutput"]
                self.assertIn("phase boundary", hook["additionalContext"])
                rows = [json.loads(line) for line in self.spool().read_text().splitlines()]
                self.assertEqual(len([r for r in rows if r["record"] == "advice_shown"]), 2)
                # Reset the world for the next host.
                shutil.rmtree(self.runtime)
                self.runtime.mkdir(parents=True)

    def test_advice_delivery_never_touches_sqlite(self):
        self.enroll()
        self.write_advice(f"{self.sid}:stage_accepted:job-1:1")
        store = Store(self.runtime)  # a real store the hook must not write to
        store.save({"id": "job-1", "status": "running"})
        store.db.close()
        before = {path.name: path.read_bytes()
                  for path in sorted(self.runtime.rglob("*")) if path.is_file()}
        proc, _ = self.run_hook("claude", "UserPromptSubmit",
                                {"cwd": str(self.repo), "prompt": "next"})
        self.assertEqual(proc.returncode, 0)
        after = {path.name: path.read_bytes()
                 for path in sorted(self.runtime.rglob("*")) if path.is_file()}
        changed = {name for name in after if before.get(name) != after[name]}
        self.assertTrue(changed <= {self.spool().name, "state.sqlite3-shm"}, changed)
        self.assertEqual(after["state.sqlite3"], before["state.sqlite3"])

    def test_unenrolled_folder_and_missing_advice_deliver_nothing(self):
        proc, _ = self.run_hook("claude", "UserPromptSubmit",
                                {"cwd": str(self.repo), "prompt": "next"})
        self.assertEqual((proc.returncode, proc.stderr, proc.stdout), (0, "", ""))
        self.enroll()
        proc, _ = self.run_hook("claude", "UserPromptSubmit",
                                {"cwd": str(self.repo), "prompt": "next"})
        self.assertEqual((proc.returncode, proc.stderr, proc.stdout), (0, "", ""))
        # Enrollment captures the prompt (the 2b spool), but with no advice
        # file nothing else appears: no state dir, no advice_shown line.
        rows = [json.loads(line) for line in self.spool().read_text().splitlines()]
        self.assertEqual([row["record"] for row in rows], ["user_prompt"])
        self.assertFalse((self.runtime / "context" / "state").exists())

    def test_oversized_reminder_is_truncated_to_the_bound(self):
        self.enroll()
        # A reminder larger than the delivery bound but still a parseable
        # advice file: delivered truncated to ADVICE_MAX bytes.
        self.write_advice("b1", reminder="x" * 1500)
        proc, _ = self.run_hook("claude", "UserPromptSubmit",
                                {"cwd": str(self.repo), "prompt": "next"})
        hook = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertLessEqual(len(hook["additionalContext"].encode("utf-8")), 600)
        # A file beyond the read bound is foreign/corrupt: fail open, silent.
        self.write_advice("b2", reminder="y" * 5000)
        proc, _ = self.run_hook("claude", "UserPromptSubmit",
                                {"cwd": str(self.repo), "prompt": "more"})
        self.assertEqual((proc.returncode, proc.stderr, proc.stdout), (0, "", ""))


# -- Task 4 review carry-overs (failing-first) -------------------------------

class EvidenceRefsRaceTests(PolicyTestCase):
    def test_vanishing_review_package_does_not_raise(self):
        package_dir = self.runtime / "review-packages" / "interactive"
        package_dir.mkdir(parents=True)
        for name, call in (("a.json", "callAAA"), ("b.json", "callBBB")):
            (package_dir / name).write_text(json.dumps(
                {"implementer_call": call, "spec_verdict": "pass"}))
        real_stat = Path.stat

        def stat_that_loses_one(path, *args, **kwargs):
            if getattr(path, "name", None) == "a.json":
                raise OSError("deleted between exists() and stat()")
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(Path, "stat", stat_that_loses_one):
            refs = restore._evidence_refs(self.store, str(self.repo),
                                          {"calls": [{"id": "callAAA"}],
                                           "loops": []})
        self.assertIn("a.json", "\n".join(refs))


class PostCompactRegistrationTests(unittest.TestCase):
    """The Codex hooks config accepts PostCompact (verified offline from the
    installed codex-cli 0.166.0 binary: its hooks-config event enum includes
    PostCompact), so the installer registers it for Codex only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.script = self.home / "checkout" / "trypulacion-hook"
        self.script.parent.mkdir(parents=True)
        shutil.copy2(HOOK_SOURCE, self.script)
        self.files = [("claude", self.home / ".claude" / "settings.json"),
                      ("codex", self.home / ".codex" / "hooks.json")]
        # The harness exports this while a job runs (as it does for this
        # test run itself); the install round trip needs it gone, exactly
        # like tests.test_hook_install's own case.
        self.job = os.environ.pop("AGENT_MANAGER_JOB", None)
        if self.job is not None:
            self.addCleanup(os.environ.__setitem__, "AGENT_MANAGER_JOB", self.job)

    def read(self, path):
        return json.loads(path.read_text())

    def marked(self, path):
        return [handler["command"]
                for groups in self.read(path)["hooks"].values()
                for group in groups for handler in group["hooks"]]

    def test_postcompact_registered_for_codex_only_and_the_round_trip(self):
        from agent_harness import hook_install
        results = hook_install.install_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["installed", "installed"])
        codex_events = set(self.read(self.files[1][1])["hooks"])
        self.assertIn("PostCompact", codex_events)
        claude_events = set(self.read(self.files[0][1])["hooks"])
        self.assertNotIn("PostCompact", claude_events)
        # The marked PostCompact handler runs the standalone script for codex.
        (postcompact,) = [command for command in self.marked(self.files[1][1])
                          if command.endswith("PostCompact")]
        self.assertIn("--host codex", postcompact)
        # Idempotent: a second install changes nothing.
        results = hook_install.install_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results],
                         ["already_installed", "already_installed"])
        # The uninstall round trip removes every marked handler again.
        results = hook_install.uninstall_hooks(self.files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["removed", "removed"])
        for _, path in self.files:
            self.assertFalse(path.exists() and self.read(path).get("hooks"),
                             f"{path} carries no marked hooks after uninstall")


# -- configuration and attribution -------------------------------------------

class ConfigPolicyTests(unittest.TestCase):
    def test_default_policy_is_eighty_percent(self):
        self.assertEqual(Config().context_policy, {"threshold": 0.80})
        self.assertEqual(context_policy.DEFAULT_POLICY, {"threshold": 0.80})

    def test_the_threshold_is_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"context_policy": {"threshold": 0.9}}))
            self.assertEqual(Config.load(path).context_policy, {"threshold": 0.9})
            for bad in (0, 1.5, "80", None):
                path.write_text(json.dumps({"context_policy": {"threshold": bad}}))
                with self.assertRaises(ValueError):
                    Config.load(path)


class AttributionTests(unittest.TestCase):
    def test_catalog_records_source_commit_license_and_qualification(self):
        text = (REPO / "docs" / "ECC_EXPERTISE_CATALOG.md").read_text()
        self.assertIn("strategic-compact", text)
        self.assertIn("d2ef2680", text)
        self.assertIn("MIT", text)
        self.assertIn("Task 9", text)
        # The adapter qualification is offline-only: runtime-verified stays
        # unset until both host cases pass on a real session.
        self.assertIn("not runtime-verified", text)
        # No ECC LLM-summary or compaction hook is enabled by the setup.
        self.assertIn("no ECC compaction or summary hook", text)

    def test_the_guide_carries_the_short_ecc_derived_rules(self):
        text = (REPO / "skills" / "trypulacion" / "context.md").read_text().lower()
        for phrase in ("save and verify", "phase boundary", "second summary",
                       "strategic-compact", "d2ef2680", "mit"):
            self.assertIn(phrase, text)


if __name__ == "__main__":
    unittest.main()
