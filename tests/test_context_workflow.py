"""Stage 5 Task 9a: the offline workflow fixtures, one test each.

Every test drives the real controller code through the drivers in
``tests/context_test/fixtures.py`` — the context store, restore snapshots,
the maintenance queue's graph refresh, the headless engine, the interactive
CLI, the standalone hook, the OCR reviewer — with fakes for Pi, OCR,
claude-mem and the hosts (never a model call, never a real transcript, and
claude-mem pinned to a closed port or a task-owned fake worker).

Both manager hosts (Claude, Codex) and both interfaces (interactive,
headless) run wherever their behavior differs. Each fixture asserts the
plan's recovery gate — original objective, unresolved requests,
workers/loops, exact authority and next action restored; late events
replayed; zero duplicate dispatches — plus the fixture's own subject.
A fixture's gate is ``True`` only for the dimensions that fixture
observes; the rest read ``None`` (unobserved, never a guessed ``True``).
``assertGateHonesty`` pins each fixture's observed set.

Fixture status against the branch (recorded at RED, Task 9a): every
fixture below passed from the start — the behavior exists from Tasks
1-8c; these tests are the qualification the plan requires, not new
production behavior. The one production change this task makes is the
measurement tool ``tests/context_test/measure.py`` (test-first in
``tests/test_context_measure.py``).
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tests.context_test import fixtures


def assertGate(case, report):
    """The plan's recovery gate: nothing is ever False, and no dispatch
    was duplicated. The report rides along in the failure message."""
    gate = report["gate"]
    for key, value in gate.items():
        case.assertFalse(value is False,
                         f"{report['fixture']}: gate {key} is False\n{report}")
    case.assertEqual(gate["duplicate_dispatches"], 0,
                     f"{report['fixture']}: duplicate dispatch\n{report}")


def assertGateHonesty(case, report, observed):
    """A fixture's gate is True ONLY for the dimensions that fixture
    observes; every other dimension is None (unobserved), never a guessed
    True. `observed` names the gate keys (besides duplicate_dispatches)
    the fixture really asserts."""
    gate = report["gate"]
    for key, value in gate.items():
        if key == "duplicate_dispatches":
            continue
        if key in observed:
            case.assertIs(value, True,
                          f"{report['fixture']}: gate {key} should be "
                          f"observed True\n{report}")
        else:
            case.assertIsNone(value,
                              f"{report['fixture']}: gate {key} is not "
                              f"observed by this fixture\n{report}")


class WorldTestCase(unittest.TestCase):
    """One workflow world per test; closed even on failure."""

    def world(self, **kwargs):
        world = fixtures.WorkflowWorld(**kwargs)
        self.addCleanup(world.close)
        return world


# -- fixture 1: a worker running during a native compaction -------------------

class WorkerDuringCompactionTests(WorldTestCase):
    def test_hook_ignores_ambient_profile_and_writes_checkout_spool(self):
        world = self.world()
        sid = world.enroll()["session_id"]
        with mock.patch.dict("os.environ", {"TRYPULACION_HOME": str(world.root / "ambient")}):
            proc, _, spooled = world.run_hook(
                "claude", "SessionStart", {"cwd": str(world.repo), "source": "compact"},
                session_id=sid)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNotNone(spooled)
        self.assertTrue((world.hook.hook_runtime / "context" / "spool" / f"{sid}.jsonl").is_file())

    def test_worker_survives_native_compaction_without_duplicate_dispatch(self):
        for host in ("claude", "codex"):
            for interface in ("interactive", "headless"):
                with self.subTest(host=host, interface=interface):
                    world = self.world()
                    report = fixtures.worker_during_native_compaction(
                        world, host, interface)
                    assertGate(self, report)
                    observed = (fixtures.GATE_KEYS if interface == "interactive"
                                else ("objective_restored",
                                      "workers_and_loops_restored",
                                      "authority_identical",
                                      "next_action_restored"))
                    assertGateHonesty(self, report, observed)
                    self.assertEqual(report["hook"]["returncode"], 0, report)
                    self.assertTrue(report["hook"]["spooled"], report)
                    # Claude re-injects through SessionStart compact (one JSON
                    # object); Codex's PostCompact records the compaction and
                    # stays silent (the offline-verified limitation, Task 4).
                    if host == "claude" and interface == "interactive":
                        self.assertEqual(report["hook"]["stdout_lines"], 1, report)
                    if host == "codex" and interface == "interactive":
                        self.assertEqual(report["hook"]["stdout_lines"], 0, report)
                    self.assertTrue(report["notice_after_compaction"], report)
                    if interface == "interactive":
                        self.assertTrue(report["notice_cleared"], report)
                        self.assertEqual(report["state_exit"], 0, report)
                    if interface == "headless":
                        self.assertFalse(report["wake_progressed"], report)
                        self.assertEqual(report["job_after"], report["job_before"],
                                         report)


# -- fixture 2: stage acceptance followed by a graph refresh (Task 7) ---------

class AcceptanceGraphRefreshTests(WorldTestCase):
    def test_acceptance_queues_and_runs_the_stage_graph_refresh(self):
        for host in ("claude", "codex"):
            for interface in ("interactive", "headless"):
                with self.subTest(host=host, interface=interface):
                    world = self.world()
                    report = fixtures.acceptance_then_graph_refresh(
                        world, host, interface)
                    assertGate(self, report)
                    observed = (("unresolved_requests_restored",
                                 "next_action_restored", "late_events_replayed")
                                if interface == "interactive"
                                else ("objective_restored",
                                      "next_action_restored"))
                    assertGateHonesty(self, report, observed)
                    self.assertEqual(report["builds"], 1, report)
                    if interface == "interactive":
                        self.assertEqual(report["task_state"], "done", report)
                        self.assertEqual(report["stage_accepted_events"], 1, report)
                        # The refreshed binding is the session's current graph
                        # (its indexed tree matches the worktree's HEAD).
                        binding = report["binding"]
                        self.assertIsNotNone(binding, report)
                        self.assertEqual(binding["freshness"],
                                         "matches_working_tree", report)
                    else:
                        self.assertEqual(report["task_states"], ["done"], report)
                        self.assertEqual(report["final_status"], "completed", report)
                        self.assertEqual(len(report["queued_tasks"]), 1, report)


# -- fixture 3: a user correction arriving around a compaction ---------------

class UserCorrectionAroundCompactionTests(WorldTestCase):
    def test_correction_replays_as_an_unresolved_user_request(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                world = self.world()
                report = fixtures.user_correction_around_compaction(world, host)
                assertGate(self, report)
                assertGateHonesty(self, report, fixtures.GATE_KEYS)
                self.assertTrue(report["notice_after_compaction"], report)
                self.assertTrue(report["notice_cleared"], report)
                self.assertEqual(report["state_exit"], 0, report)
                # Replayed as unresolved, and the compacted summary's claim
                # never enters the re-injected block.
                self.assertEqual([item["seq"] for item in report["unresolved"]],
                                 [report["correction_seq"]], report)
                self.assertIn("Correction: the greeting must also cover the docs.",
                              report["unresolved"][0]["text"])
                self.assertTrue(report["summary_claim_absent"], report)


# -- fixture 4: two worktrees -------------------------------------------------

class TwoWorktreesTests(WorldTestCase):
    def test_two_worktrees_stay_separate_sessions_exports_bindings_projects(self):
        world = self.world()
        report = fixtures.two_worktrees(world)
        assertGate(self, report)
        assertGateHonesty(self, report, ("workers_and_loops_restored",
                                         "next_action_restored"))
        self.assertTrue(report["session_ids_differ"], report)
        self.assertTrue(report["exports_differ"], report)
        # claude-mem's own path rule: a linked worktree is its own project.
        self.assertEqual(report["claude_mem_projects"][1],
                         report["claude_mem_projects"][0] + "/wt2", report)
        # One acceptance (worktree two): exactly that worktree's refresh.
        self.assertEqual(len(report["task_worktrees"]), 1, report)
        self.assertNotIn(str(world.repo), report["task_worktrees"], report)
        # Each worktree's authority carries only its own call.
        self.assertEqual(report["authority_one"], ["call9a0000w1"], report)
        self.assertEqual(report["authority_two"], ["call9a0000w2"], report)


# -- fixture 5: compaction with and without a supported hook -----------------

class CompactionHookSupportTests(WorldTestCase):
    def test_supported_hook_reinjects_and_the_gap_is_a_reported_notice(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host):
                world = self.world()
                report = fixtures.compaction_hook_support(world, host)
                assertGate(self, report)
                assertGateHonesty(self, report, ("next_action_restored",
                                                 "late_events_replayed"))
                # Without the hook: unsupported, the reason names the
                # fallback command, and the transcript-detected compaction
                # raises the notice until `interactive state` re-reads.
                self.assertFalse(report["unsupported"]["supported"], report)
                self.assertIn("interactive state",
                              report["unsupported"]["reason"], report)
                self.assertIn("host_compaction", report["imported_kinds"], report)
                self.assertTrue(report["notice_without_hook"], report)
                self.assertTrue(report["notice_cleared_after_state"], report)
                self.assertEqual(report["state_exit"], 0, report)
                # With the marked hook installed: supported (Codex keeps its
                # documented PostCompact limitation in the reason) and the
                # real hook run re-injects/records within its time bound.
                self.assertTrue(report["supported"]["supported"], report)
                if host == "codex":
                    self.assertIn("PostCompact", report["supported"]["reason"] or "",
                                  report)
                self.assertTrue(report["hook_reinjection"] or host == "codex", report)
                self.assertLess(report["hook_seconds"], 5.0, report)


# -- fixture 6: missing plugin trust (Task 1 hold reasons) --------------------

class MissingPluginTrustTests(WorldTestCase):
    def test_enabled_untrusted_plugin_is_unavailable_with_actionable_warning(self):
        from test_manager_profile import ProfileTestCase
        from agent_harness import manager_profile
        world = ProfileTestCase('setUp')
        world.setUp()
        self.addCleanup(world.doCleanups)
        (world.codex_home / 'hooks.json').unlink()
        config = world.codex_home / 'config.toml'
        config.write_text(config.read_text() + '\n[mcp_servers.context-mode]\ncommand = "context-mode"\n')
        before = config.read_bytes()
        untrusted = {'state': 'untrusted', 'enabled': True, 'available_in_mode': True,
                     'basis': 'host reports plugin is untrusted', 'tools': ['ctx_execute']}
        with mock.patch.object(manager_profile, '_context_mode_component', return_value=untrusted):
            profile = world.resolve('codex', 'headless')
        self.assertEqual(manager_profile.hold_reasons(profile), [])
        self.assertFalse(profile['context_mode']['available_in_mode'])
        self.assertNotIn('context-mode', [entry['name'] for entry in profile['mcp_servers']])
        self.assertTrue(any(item['capability'] == 'context_mode' and 'trust' in item['reason']
                            and 'host' in item['reason'] for item in profile['limitations']))
        self.assertEqual(config.read_bytes(), before)

    def test_missing_plugin_warns_and_untrusted_harness_hook_still_holds(self):
        from test_manager_profile import ProfileTestCase
        world = ProfileTestCase("setUp")
        world.setUp()
        self.addCleanup(world.doCleanups)
        report = fixtures.missing_plugin_trust(world)
        assertGate(self, report)
        assertGateHonesty(self, report, ("next_action_restored",))
        # Codex cannot verify hook trust offline: the launch holds with the
        # fix; Claude's settings-resident hooks need no separate grant.
        self.assertTrue(report["holds"]["codex"], report)
        self.assertIn("/hooks", report["holds"]["codex"][0], report)
        self.assertTrue(report["claude_not_held"], report)
        # Optional plugins cannot hold launch; the profile names an actionable fix.
        self.assertEqual(report["missing_integration_holds"], [], report)
        self.assertIn("integration_sources.superpowers", report["missing_integration_warning"], report)
        self.assertFalse(report["untrusted_plugin_available"], report)
        self.assertIn("host settings", report["untrusted_plugin_warning"], report)
        self.assertTrue(report["host_settings_unchanged"], report)
        # A clean profile holds nothing: the launch may proceed.
        self.assertEqual(report["clean_holds"], {"codex": [], "claude": []}, report)


# -- fixture 7: worker quota exhaustion --------------------------------------

class WorkerQuotaExhaustionTests(WorldTestCase):
    def test_exhausted_worker_account_holds_without_retry_or_switch(self):
        world = self.world()
        report = fixtures.worker_quota_exhaustion(world)
        assertGate(self, report)
        assertGateHonesty(self, report, ("objective_restored",
                                         "workers_and_loops_restored",
                                         "next_action_restored"))
        self.assertTrue(report["held_not_switched"], report)
        # A plain call and a fix loop are both refused worker_drained, and
        # neither leaves controller records behind (no phantom work).
        self.assertEqual(report["plain_call_refusal"]["status"], "worker_drained",
                         report)
        self.assertEqual(report["second_refusal"]["status"], "worker_drained", report)
        self.assertEqual(report["call_dirs_after_refusals"], [], report)
        self.assertEqual(report["loop_dirs_after_refusal"], [], report)
        # The headless job pauses for the reset, stays paused on the next
        # wake (no tight retry), then completes the SAME objective after it.
        self.assertEqual(report["job_paused"]["status"], "paused_usage", report)
        self.assertTrue(report["job_paused"]["resume_at"], report)
        self.assertEqual(report["job_still_held"]["status"], "paused_usage", report)
        self.assertEqual(report["job_finished"]["status"], "completed", report)
        self.assertEqual(report["objective"], fixtures.OBJECTIVE, report)


# -- fixture 8: claude-mem outage --------------------------------------------

class ClaudeMemOutageTests(WorldTestCase):
    def test_outage_answers_unavailable_and_reinjection_is_unaffected(self):
        world = self.world()
        report = fixtures.claude_mem_outage(world)
        assertGate(self, report)
        assertGateHonesty(self, report, ("objective_restored",
                                         "workers_and_loops_restored",
                                         "authority_identical",
                                         "next_action_restored"))
        self.assertTrue(report["outage_honest"], report)
        self.assertEqual(report["outage_refs"]["status"], "unavailable", report)
        self.assertEqual(report["healthy_refs"]["status"], "ok", report)
        # The controller half of the snapshot is byte-identical healthy or
        # not, and the re-injected block still names the running call.
        self.assertTrue(report["re_injection_unaffected"], report)
        self.assertTrue(report["controller_half_identical"], report)
        self.assertTrue(report["block_names_call"], report)
        self.assertEqual(report["state_exit"], 0, report)


# -- fixture 9: partial OCR results ------------------------------------------

class PartialOcrResultsTests(unittest.TestCase):
    def test_partial_results_hold_never_pass_and_never_fall_back(self):
        report = fixtures.partial_ocr_results()
        assertGate(self, report)
        assertGateHonesty(self, report, ("next_action_restored",))
        self.assertTrue(report["never_a_pass"], report)
        self.assertTrue(report["no_fallback"], report)
        self.assertEqual(report["review_runs"], 1, report)
        self.assertEqual(report["held_record"]["status"], "held", report)
        self.assertEqual(report["held_record"]["failure"], "unknown_coverage",
                         report)
        self.assertEqual(report["held_record"]["quality"], "unknown", report)
        self.assertIs(report["held_record"]["complete"], False, report)
        self.assertEqual(report["budget_normalize"]["failure"], "budget", report)
        self.assertIs(report["budget_normalize"]["complete"], False, report)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
