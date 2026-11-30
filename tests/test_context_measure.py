"""Stage 5 Task 9a: the measurement tool, test-first.

``tests/context_test/measure.py BASELINE CANDIDATE --output RESULT.json``
consumes version-1 and version-2 run manifests (version 2 adds
explicitly-unknown output volume) and emits the quality, recovery,
usage, output-volume and latency comparisons the plan's completion
gates read.
The rules under test are the plan's own: unknown usage stays unknown and
is never zero; failed or early-stopped runs are included and flagged,
never dropped; a comparative savings claim needs at least three matched
repetitions per arm with identical objectives, fixtures, checks and model
identities — anything less says "insufficient for a claim"; output routing
(Context Mode/RTK bytes) and compaction/re-injection are reported as
separate sections so causes stay visible; and the output is deterministic.

Everything here is synthetic manifests in a temp directory — no model
call, no transcript, no secret anywhere.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MEASURE = REPO / "tests" / "context_test" / "measure.py"


def manifest(run_id, **overrides):
    """A well-formed version-1 run manifest with sane defaults."""
    record = {
        "schema_version": 1,
        "run_id": run_id,
        "source_hash": "s" * 16,
        "profile_hash": "p" * 16,
        "toolchain_hash": "t" * 16,
        "host": "claude",
        "provider": "zai",
        "model": "glm-5.3",
        "effort": "max",
        "objective": "Add the greeting module with its documented helper",
        "fixtures": ["worker_during_native_compaction",
                     "user_correction_around_compaction"],
        "checks": ["python3 -m unittest tests.test_context_workflow"],
        "acceptance": [
            {"criterion": "the module exists", "passed": True},
            {"criterion": "the helper is documented", "passed": True}],
        "receipts": [
            {"kind": "compaction", "source": "claude", "restored": True},
            {"kind": "re_injection", "objective_restored": True,
             "unresolved_requests_restored": True,
             "workers_and_loops_restored": True, "authority_identical": True,
             "next_action_restored": True, "late_events_replayed": True,
             "duplicate_dispatches": 0}],
        "calls": {"worker": [f"{run_id}-w1"], "review": [f"{run_id}-r1"],
                  "maintenance": [f"{run_id}-m1"], "ocr": []},
        "usage": {
            "manager": {"input_tokens": 1000, "output_tokens": 100,
                        "cache_read_tokens": 500},
            "workers": {"input_tokens": 2000, "output_tokens": 200,
                        "cache_read_tokens": 1000},
            "reviewers": {"input_tokens": 300, "output_tokens": 30,
                          "cache_read_tokens": 150},
            "maintenance": {"input_tokens": 100, "output_tokens": 10,
                            "cache_read_tokens": 50},
            "ocr": None},
        "output_volume": {"raw_bytes": 10000, "displayed_bytes": 4000,
                          "context_mode_bytes": 3000, "rtk_bytes": 1000},
        "durations": {"total_seconds": 120.0, "plan_seconds": 10.0,
                      "worker_seconds": 90.0, "review_seconds": 20.0},
        "artifacts": [f"runs/{run_id}/report.json"],
        "outcome": {"status": "completed"},
    }
    record.update(overrides)
    return record


def arm(tmp, name, records):
    directory = Path(tmp.name if hasattr(tmp, "name") else tmp) / name
    directory.mkdir(parents=True, exist_ok=True)
    for record in records:
        (directory / f"{record['run_id']}.json").write_text(
            json.dumps(record, indent=2) + "\n")
    return directory


def measure(baseline, candidate, output):
    return subprocess.run([sys.executable, str(MEASURE), str(baseline),
                           str(candidate), "--output", str(output)],
                          capture_output=True, text=True, timeout=120)


#: The report the version-1 tool emits today for the all-known golden
#: scenario in UnknownOutputVolumeTests: the byte-identical guard for
#: schema version 2 — known output volume must change nothing anywhere.
GOLDEN_KNOWN_VOLUME_REPORT = r"""{
  "arms": {
    "baseline": {
      "completed": 2,
      "early_stopped": 0,
      "failed": 0,
      "flagged_runs": [],
      "runs": 2
    },
    "candidate": {
      "completed": 1,
      "early_stopped": 0,
      "failed": 0,
      "flagged_runs": [],
      "runs": 1
    }
  },
  "compaction": {
    "baseline": {
      "compaction_receipts": 2,
      "re_injection_receipts": 2
    },
    "candidate": {
      "compaction_receipts": 1,
      "re_injection_receipts": 1
    }
  },
  "latency": {
    "baseline": {
      "mean_seconds": {
        "plan_seconds": 10.0,
        "review_seconds": 20.0,
        "total_seconds": 120.0,
        "worker_seconds": 90.0
      },
      "runs": 2,
      "totals_seconds": {
        "plan_seconds": 20.0,
        "review_seconds": 40.0,
        "total_seconds": 240.0,
        "worker_seconds": 180.0
      }
    },
    "candidate": {
      "mean_seconds": {
        "plan_seconds": 10.0,
        "review_seconds": 20.0,
        "total_seconds": 120.0,
        "worker_seconds": 90.0
      },
      "runs": 1,
      "totals_seconds": {
        "plan_seconds": 10.0,
        "review_seconds": 20.0,
        "total_seconds": 120.0,
        "worker_seconds": 90.0
      }
    }
  },
  "output_volume": {
    "baseline": {
      "context_mode_bytes": 9000,
      "displayed_bytes": 12000,
      "raw_bytes": 30000,
      "rtk_bytes": 3000
    },
    "candidate": {
      "context_mode_bytes": 2500,
      "displayed_bytes": 4100,
      "raw_bytes": 9000,
      "rtk_bytes": 900
    }
  },
  "quality": {
    "baseline": {
      "acceptance_criteria": 2,
      "completed_runs": 2,
      "criteria": {
        "the helper is documented": {
          "passed": 2,
          "runs": 2
        },
        "the module exists": {
          "passed": 2,
          "runs": 2
        }
      }
    },
    "candidate": {
      "acceptance_criteria": 2,
      "completed_runs": 1,
      "criteria": {
        "the helper is documented": {
          "passed": 1,
          "runs": 1
        },
        "the module exists": {
          "passed": 1,
          "runs": 1
        }
      }
    }
  },
  "recovery": {
    "baseline": {
      "duplicate_dispatches_total": 0,
      "gates": {
        "authority_identical": {
          "observed": 2,
          "true": 2
        },
        "late_events_replayed": {
          "observed": 2,
          "true": 2
        },
        "next_action_restored": {
          "observed": 2,
          "true": 2
        },
        "objective_restored": {
          "observed": 2,
          "true": 2
        },
        "unresolved_requests_restored": {
          "observed": 2,
          "true": 2
        },
        "workers_and_loops_restored": {
          "observed": 2,
          "true": 2
        }
      },
      "re_injection_receipts": 2
    },
    "candidate": {
      "duplicate_dispatches_total": 0,
      "gates": {
        "authority_identical": {
          "observed": 1,
          "true": 1
        },
        "late_events_replayed": {
          "observed": 1,
          "true": 1
        },
        "next_action_restored": {
          "observed": 1,
          "true": 1
        },
        "objective_restored": {
          "observed": 1,
          "true": 1
        },
        "unresolved_requests_restored": {
          "observed": 1,
          "true": 1
        },
        "workers_and_loops_restored": {
          "observed": 1,
          "true": 1
        }
      },
      "re_injection_receipts": 1
    }
  },
  "routing": {
    "baseline": {
      "context_mode_bytes": 9000,
      "rtk_bytes": 3000
    },
    "candidate": {
      "context_mode_bytes": 2500,
      "rtk_bytes": 900
    }
  },
  "savings_claim": {
    "matched_repetitions": {
      "baseline": 1,
      "candidate": 1
    },
    "pairing": [
      {
        "baseline_left_out": [
          "b2"
        ],
        "baseline_runs": [
          "b1"
        ],
        "candidate_left_out": [],
        "candidate_runs": [
          "c1"
        ],
        "identity": {
          "checks": [
            "python3 -m unittest tests.test_context_workflow"
          ],
          "effort": "max",
          "fixtures": [
            "worker_during_native_compaction",
            "user_correction_around_compaction"
          ],
          "host": "claude",
          "model": "glm-5.3",
          "objective": "Add the greeting module with its documented helper",
          "provider": "zai"
        },
        "pairs": 1
      }
    ],
    "reason": "a comparative savings claim needs at least 3 matched pairs in ONE shared workload identity \u2014 a claim is about one workload, never pairs summed across mixed identities \u2014 and no unknown token usage inside that workload's paired runs; pairs per workload identity: 1 \u2014 no workload reached 3 matched pairs",
    "status": "insufficient for a claim"
  },
  "schema_version": 1,
  "tool": "tests/context_test/measure.py",
  "usage": {
    "baseline": {
      "maintenance": {
        "cache_read_tokens": 100,
        "input_tokens": 200,
        "known_runs": 2,
        "output_tokens": 20,
        "unknown_fields": [],
        "unknown_runs": 0
      },
      "manager": {
        "cache_read_tokens": 1000,
        "input_tokens": 2000,
        "known_runs": 2,
        "output_tokens": 200,
        "unknown_fields": [],
        "unknown_runs": 0
      },
      "ocr": {
        "cache_read_tokens": 0,
        "input_tokens": 0,
        "known_runs": 0,
        "output_tokens": 0,
        "unknown_fields": [],
        "unknown_runs": 2
      },
      "reviewers": {
        "cache_read_tokens": 300,
        "input_tokens": 600,
        "known_runs": 2,
        "output_tokens": 60,
        "unknown_fields": [],
        "unknown_runs": 0
      },
      "runs_counted": 2,
      "workers": {
        "cache_read_tokens": 2000,
        "input_tokens": 4000,
        "known_runs": 2,
        "output_tokens": 400,
        "unknown_fields": [],
        "unknown_runs": 0
      }
    },
    "candidate": {
      "maintenance": {
        "cache_read_tokens": 50,
        "input_tokens": 100,
        "known_runs": 1,
        "output_tokens": 10,
        "unknown_fields": [],
        "unknown_runs": 0
      },
      "manager": {
        "cache_read_tokens": 500,
        "input_tokens": 1000,
        "known_runs": 1,
        "output_tokens": 100,
        "unknown_fields": [],
        "unknown_runs": 0
      },
      "ocr": {
        "cache_read_tokens": 0,
        "input_tokens": 0,
        "known_runs": 0,
        "output_tokens": 0,
        "unknown_fields": [],
        "unknown_runs": 1
      },
      "reviewers": {
        "cache_read_tokens": 150,
        "input_tokens": 300,
        "known_runs": 1,
        "output_tokens": 30,
        "unknown_fields": [],
        "unknown_runs": 0
      },
      "runs_counted": 1,
      "workers": {
        "cache_read_tokens": 1000,
        "input_tokens": 2000,
        "known_runs": 1,
        "output_tokens": 200,
        "unknown_fields": [],
        "unknown_runs": 0
      }
    },
    "comparison": {
      "maintenance": {
        "baseline_known_runs": 2,
        "baseline_tokens": 320,
        "candidate_known_runs": 1,
        "candidate_tokens": 160,
        "delta_percent": -50.0,
        "delta_tokens": -160,
        "unknown": false
      },
      "manager": {
        "baseline_known_runs": 2,
        "baseline_tokens": 3200,
        "candidate_known_runs": 1,
        "candidate_tokens": 1600,
        "delta_percent": -50.0,
        "delta_tokens": -1600,
        "unknown": false
      },
      "ocr": {
        "baseline_known_runs": 0,
        "candidate_known_runs": 0,
        "unknown": true
      },
      "reviewers": {
        "baseline_known_runs": 2,
        "baseline_tokens": 960,
        "candidate_known_runs": 1,
        "candidate_tokens": 480,
        "delta_percent": -50.0,
        "delta_tokens": -480,
        "unknown": false
      },
      "workers": {
        "baseline_known_runs": 2,
        "baseline_tokens": 6400,
        "candidate_known_runs": 1,
        "candidate_tokens": 3200,
        "delta_percent": -50.0,
        "delta_tokens": -3200,
        "unknown": false
      }
    }
  }
}
"""


class MeasureTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctx9a-measure-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / "RESULT.json"

    def run_measure(self, baseline, candidate):
        proc = measure(baseline, candidate, self.output)
        result = None
        if self.output.is_file():
            result = json.loads(self.output.read_text())
        return proc, result


class SchemaValidationTests(MeasureTestCase):
    def test_well_formed_arms_produce_a_version_one_result(self):
        baseline = arm(self.tmp, "base", [manifest("b1"), manifest("b2")])
        candidate = arm(self.tmp, "cand", [manifest("c1"), manifest("c2")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(result["schema_version"], 1)
        for section in ("quality", "recovery", "usage", "output_volume",
                        "latency", "routing", "compaction", "savings_claim"):
            self.assertIn(section, result)

    def test_an_unknown_manifest_version_is_refused_by_name(self):
        baseline = arm(self.tmp, "base", [manifest("b1", schema_version=3)])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(result)
        self.assertIn("schema_version", proc.stderr)
        self.assertIn("b1", proc.stderr)

    def test_missing_required_fields_are_refused_by_name(self):
        broken = manifest("b1")
        del broken["objective"]
        baseline = arm(self.tmp, "base", [broken])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(result)
        self.assertIn("objective", proc.stderr)

    def test_a_missing_arm_directory_is_refused(self):
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(self.root / "nope", candidate)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("nope", proc.stderr)

    def test_every_arm_file_may_hold_one_manifest_or_a_list(self):
        # Directory loading and file loading accept the same shapes: every
        # .json file holds one manifest or a JSON list of them, each
        # validated on its own (a broken member is refused by run id).
        directory = self.root / "base"
        directory.mkdir()
        (directory / "pair.json").write_text(json.dumps(
            [manifest("b1"), manifest("b2")]) + "\n")
        (directory / "single.json").write_text(
            json.dumps(manifest("b3")) + "\n")
        candidate = arm(self.tmp, "cand",
                        [manifest(f"c{i}") for i in range(3)])
        proc, result = self.run_measure(directory, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(result["arms"]["baseline"]["runs"], 3,
                         result["arms"]["baseline"])
        # A broken list member is refused by its run id, not the file.
        (directory / "pair.json").write_text(json.dumps(
            [manifest("b1"), manifest("b2", schema_version=3)]) + "\n")
        proc, result = self.run_measure(directory, candidate)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("b2", proc.stderr)
        self.assertIn("schema_version", proc.stderr)


class UnknownUsageTests(MeasureTestCase):
    def test_unknown_usage_stays_unknown_and_is_never_zero(self):
        # The candidate never learned its OCR or maintenance usage: those
        # actors must read unknown, and no unknown may become a 0 delta.
        candidate_record = manifest("c1")
        candidate_record["usage"]["ocr"] = None
        del candidate_record["usage"]["maintenance"]
        baseline = arm(self.tmp, "base", [manifest("b1")])
        candidate = arm(self.tmp, "cand", [candidate_record])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        comparison = result["usage"]["comparison"]
        self.assertTrue(comparison["ocr"]["unknown"], comparison)
        self.assertTrue(comparison["maintenance"]["unknown"], comparison)
        self.assertNotIn("delta_tokens", comparison["ocr"])
        # Known actors still compare by their real numbers.
        self.assertFalse(comparison["workers"]["unknown"], comparison)
        self.assertIn("delta_tokens", comparison["workers"])

    def test_a_null_token_field_stays_unknown_and_blocks_the_claim(self):
        # One candidate run reports workers.output_tokens null: that field
        # is unknown for the actor AND the arm (never summed as zero), the
        # workers comparison carries no delta, and the savings claim is
        # blocked, naming the run whose usage is incomplete.
        partial = manifest("c1")
        partial["usage"]["workers"]["output_tokens"] = None
        baseline = arm(self.tmp, "base",
                       [manifest(f"b{i}") for i in range(3)])
        candidate = arm(self.tmp, "cand",
                        [partial, manifest("c2"), manifest("c3")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        workers = result["usage"]["candidate"]["workers"]
        self.assertEqual(workers["unknown_fields"], ["output_tokens"],
                         workers)
        self.assertIsNone(workers["output_tokens"], workers)
        comparison = result["usage"]["comparison"]["workers"]
        self.assertTrue(comparison["unknown"], comparison)
        self.assertNotIn("delta_tokens", comparison, comparison)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertIn("c1", claim["reason"], claim)
        self.assertIn("workers.output_tokens", claim["reason"], claim)

    def test_an_actor_unknown_to_one_arms_paired_runs_blocks_the_claim(self):
        # 3 matched pairs, baseline ocr known, candidate ocr null: the
        # candidate's unknown OCR spend must never count as zero savings
        # against the baseline's known spend — the claim is blocked,
        # naming the actor and the arm that never learned it. (Frozen
        # rule: an actor counts in a claim only when every paired run of
        # BOTH arms reports it; an actor unknown to both arms is excluded
        # from the totals; asymmetry blocks.)
        baseline_records = []
        for i in range(3):
            record = manifest(f"b{i}")
            record["usage"]["ocr"] = {"input_tokens": 100,
                                       "output_tokens": 10,
                                       "cache_read_tokens": 0}
            baseline_records.append(record)
        baseline = arm(self.tmp, "base", baseline_records)
        candidate = arm(self.tmp, "cand",
                        [manifest(f"c{i}") for i in range(3)])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertNotIn("total_tokens", claim, claim)
        self.assertIn("ocr", claim["reason"], claim)
        self.assertIn("candidate", claim["reason"], claim)

    def test_an_actor_unknown_in_only_some_paired_runs_blocks_the_claim(self):
        # The same rule within one arm: the candidate learns ocr in 1 of
        # its 3 paired runs — a partial actor total is not a comparable
        # total, so the claim is blocked naming the actor.
        partial = manifest("c1")
        partial["usage"]["ocr"] = {"input_tokens": 100,
                                   "output_tokens": 10,
                                   "cache_read_tokens": 0}
        baseline = arm(self.tmp, "base",
                       [manifest(f"b{i}") for i in range(3)])
        candidate = arm(self.tmp, "cand",
                        [manifest("c0"), partial, manifest("c2")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertNotIn("total_tokens", claim, claim)
        self.assertIn("ocr", claim["reason"], claim)


class FailedRunInclusionTests(MeasureTestCase):
    def test_failed_and_early_stopped_runs_are_included_and_flagged(self):
        failed = manifest("c-failed", outcome={"status": "failed",
                                               "reason": "checks failed"})
        stopped = manifest("c-stopped",
                           outcome={"status": "early_stopped",
                                    "reason": "user stopped the run"})
        baseline = arm(self.tmp, "base", [manifest("b1")])
        candidate = arm(self.tmp, "cand",
                        [manifest("c1"), failed, stopped])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = result["arms"]["candidate"]
        self.assertEqual(summary["runs"], 3, summary)  # never dropped
        self.assertEqual(summary["completed"], 1, summary)
        self.assertEqual(summary["failed"], 1, summary)
        self.assertEqual(summary["early_stopped"], 1, summary)
        self.assertEqual(sorted(summary["flagged_runs"]),
                         ["c-failed", "c-stopped"], summary)
        # Their usage counts too (the failed run did spend tokens).
        usage = result["usage"]["candidate"]
        self.assertEqual(usage["runs_counted"], 3, usage)


class ThreeRepetitionRuleTests(MeasureTestCase):
    def test_two_repetitions_are_insufficient_for_a_claim(self):
        baseline = arm(self.tmp, "base", [manifest("b1"), manifest("b2")])
        candidate = arm(self.tmp, "cand", [manifest("c1"), manifest("c2")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertEqual(claim["matched_repetitions"],
                         {"baseline": 2, "candidate": 2}, claim)

    def test_three_matched_repetitions_per_arm_support_the_claim(self):
        baseline = arm(self.tmp, "base",
                       [manifest(f"b{i}", usage=manifest(f"b{i}")["usage"])
                        for i in range(3)])
        cheaper = manifest("c0")
        cheaper["usage"] = {
            "manager": {"input_tokens": 500, "output_tokens": 50,
                        "cache_read_tokens": 250},
            "workers": {"input_tokens": 1000, "output_tokens": 100,
                        "cache_read_tokens": 500},
            "reviewers": {"input_tokens": 150, "output_tokens": 15,
                          "cache_read_tokens": 75},
            "maintenance": {"input_tokens": 50, "output_tokens": 5,
                            "cache_read_tokens": 25},
            "ocr": None}
        candidate = arm(self.tmp, "cand",
                        [cheaper, manifest("c1"), manifest("c2")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "supported", claim)
        self.assertEqual(claim["matched_repetitions"],
                         {"baseline": 3, "candidate": 3}, claim)
        self.assertLess(claim["total_tokens"]["candidate"],
                        claim["total_tokens"]["baseline"], claim)

    def test_unmatched_objectives_do_not_count_as_repetitions(self):
        # A run with a different objective is a different workload: it may
        # not pad the repetition count of either arm.
        other = manifest("c-other", objective="A different objective entirely")
        baseline = arm(self.tmp, "base", [manifest("b1"), manifest("b2")])
        candidate = arm(self.tmp, "cand",
                        [manifest("c1"), manifest("c2"), other])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertEqual(claim["matched_repetitions"]["candidate"], 2, claim)

    def test_uneven_run_counts_pair_so_count_alone_cannot_look_cheaper(self):
        # 5 identical baseline runs vs 3 identical candidate runs: per
        # shared key the claim pairs exactly min(5, 3) = 3 runs per arm
        # (chosen deterministically by run id), so the extra baseline runs
        # cannot make the candidate look cheaper by count alone, and the
        # claim reports which runs were paired and which were left out.
        baseline = arm(self.tmp, "base",
                       [manifest(f"b{i}") for i in range(5)])
        candidate = arm(self.tmp, "cand",
                        [manifest(f"c{i}") for i in range(3)])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "supported", claim)
        self.assertEqual(claim["matched_repetitions"],
                         {"baseline": 3, "candidate": 3}, claim)
        self.assertEqual(claim["total_tokens"]["baseline"],
                         claim["total_tokens"]["candidate"], claim)
        self.assertEqual(claim["delta_tokens"], 0, claim)
        pairing = claim["pairing"]
        self.assertEqual(len(pairing), 1, claim)
        self.assertEqual(pairing[0]["pairs"], 3, claim)
        self.assertEqual(pairing[0]["baseline_runs"],
                         ["b0", "b1", "b2"], claim)
        self.assertEqual(pairing[0]["baseline_left_out"],
                         ["b3", "b4"], claim)
        self.assertEqual(pairing[0]["candidate_runs"],
                         ["c0", "c1", "c2"], claim)
        self.assertEqual(pairing[0]["candidate_left_out"], [], claim)
        # And a rerun pairs the same runs (the choice is deterministic).
        first = self.output.read_text()
        self.run_measure(baseline, candidate)
        self.assertEqual(self.output.read_text(), first)


class PerWorkloadClaimTests(MeasureTestCase):
    """Task 8d carry-over (the 9a review's manager decision): a savings
    claim is about ONE workload. Three matched pairs must exist within a
    single workload identity — never three pairs summed across mixed
    identities — and the per-identity pair counts are reported."""

    SECOND_OBJECTIVE = "A second, different workload entirely"

    def test_three_identities_of_one_pair_each_never_sum_to_a_claim(self):
        # Three workload identities, one matched pair each: three pairs in
        # total, but no workload reached three — mixing identities may not
        # manufacture a claim.
        baseline, candidate = [], []
        for index in range(3):
            objective = f"Workload number {index} of three"
            baseline.append(manifest(f"b{index}", objective=objective))
            candidate.append(manifest(f"c{index}", objective=objective))
        proc, result = self.run_measure(arm(self.tmp, "base", baseline),
                                        arm(self.tmp, "cand", candidate))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertNotIn("total_tokens", claim, claim)
        # The per-identity pair counts are reported: three identities, one
        # pair each — no workload reached three.
        self.assertEqual([entry["pairs"] for entry in claim["pairing"]],
                         [1, 1, 1], claim)
        self.assertIn("pairs per workload identity: 1, 1, 1", claim["reason"],
                      claim)

    def test_a_claim_covers_one_workload_only(self):
        # One workload with three matched pairs, another with one: the
        # claim is supported over the qualifying workload ONLY — the other
        # workload's runs never enter the totals (its very different usage
        # would move them if it did).
        heavy = manifest("b9", objective=self.SECOND_OBJECTIVE)
        heavy["usage"]["manager"]["input_tokens"] = 500000
        cheap = manifest("c9", objective=self.SECOND_OBJECTIVE)
        cheap["usage"]["manager"]["input_tokens"] = 1
        baseline = arm(self.tmp, "base",
                       [manifest(f"b{index}") for index in range(3)] + [heavy])
        candidate = arm(self.tmp, "cand",
                        [manifest(f"c{index}") for index in range(3)] + [cheap])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "supported", claim)
        self.assertEqual(claim["claimed_workload"]["pairs"], 3, claim)
        self.assertEqual(claim["claimed_workload"]["identity"]["objective"],
                         manifest("x")["objective"], claim)
        # Totals over the claimed workload's three pairs only (16320 per
        # arm: 3 x 5440 known tokens of the default manifest), not the
        # second workload's 500000/1 outliers.
        self.assertEqual(claim["total_tokens"],
                         {"baseline": 16320, "candidate": 16320}, claim)
        self.assertEqual(claim["delta_tokens"], 0, claim)
        # Pairing lists every identity (sorted by identity key) with its
        # pair count: the 1-pair workload first, the claimed 3-pair one.
        self.assertEqual([entry["pairs"] for entry in claim["pairing"]],
                         [1, 3], claim)

    def test_two_qualifying_workloads_cannot_be_claimed_together(self):
        # Two identities each with three matched pairs: a savings claim is
        # about ONE workload, so the tool refuses to pick or mix — it holds,
        # naming that one workload must be measured at a time.
        baseline = arm(self.tmp, "base",
                       [manifest(f"a-b{index}") for index in range(3)]
                       + [manifest(f"b-b{index}",
                                   objective=self.SECOND_OBJECTIVE)
                          for index in range(3)])
        candidate = arm(self.tmp, "cand",
                        [manifest(f"a-c{index}") for index in range(3)]
                        + [manifest(f"b-c{index}",
                                    objective=self.SECOND_OBJECTIVE)
                           for index in range(3)])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claim = result["savings_claim"]
        self.assertEqual(claim["status"], "insufficient for a claim", claim)
        self.assertNotIn("total_tokens", claim, claim)
        self.assertEqual([entry["pairs"] for entry in claim["pairing"]],
                         [3, 3], claim)
        self.assertIn("one workload at a time", claim["reason"], claim)


class SectionSeparationTests(MeasureTestCase):
    def test_routing_and_compaction_are_separate_sections(self):
        baseline = arm(self.tmp, "base", [manifest("b1")])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        routing, compaction = result["routing"], result["compaction"]
        # Routing: the Context Mode and RTK byte counts, per arm.
        for arm_name in ("baseline", "candidate"):
            self.assertIn("context_mode_bytes", routing[arm_name])
            self.assertIn("rtk_bytes", routing[arm_name])
        # Compaction: the compaction/re-injection receipts, per arm — a
        # different cause than routing, in a different section.
        for arm_name in ("baseline", "candidate"):
            self.assertIn("compaction_receipts", compaction[arm_name])
            self.assertIn("re_injection_receipts", compaction[arm_name])
        self.assertIn("raw_bytes", result["output_volume"]["baseline"])
        self.assertIn("displayed_bytes", result["output_volume"]["candidate"])


class UnknownOutputVolumeTests(MeasureTestCase):
    """Schema version 2: output volume may be honestly unknown. A run
    that could not measure a volume field reports an explicit null; the
    arm total for that field is then unknown — never zero, never a
    number — and any comparison needing it is unsupported, naming the
    field, mirroring the token-usage unknown rule. Version 1 keeps its
    exact old behaviour: integers only."""

    def golden_arms(self):
        b1 = manifest("b1")
        b1["output_volume"] = {"raw_bytes": 10000, "displayed_bytes": 4000,
                               "context_mode_bytes": 3000, "rtk_bytes": 1000}
        b2 = manifest("b2")
        b2["output_volume"] = {"raw_bytes": 20000, "displayed_bytes": 8000,
                               "context_mode_bytes": 6000, "rtk_bytes": 2000}
        c1 = manifest("c1")
        c1["output_volume"] = {"raw_bytes": 9000, "displayed_bytes": 4100,
                               "context_mode_bytes": 2500, "rtk_bytes": 900}
        return b1, b2, c1

    def v2_with_unknowns(self, run_id, **nulls):
        record = manifest(run_id, schema_version=2)
        for field in nulls:
            record["output_volume"][field] = None
        return record

    def test_version_one_still_rejects_null_output_volume(self):
        # Version 1 is unchanged: a null volume is refused by field name.
        record = manifest("b1")
        record["output_volume"]["raw_bytes"] = None
        baseline = arm(self.tmp, "base", [record])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(result)
        self.assertIn("output_volume.raw_bytes", proc.stderr)
        self.assertIn("non-negative integer", proc.stderr)

    def test_version_two_accepts_explicit_nulls(self):
        # Version 2 reports an unmeasured volume as an explicit null and
        # loads beside version 1; the report schema itself stays 1.
        baseline = arm(self.tmp, "base",
                       [self.v2_with_unknowns("b1", raw_bytes=None,
                                              rtk_bytes=None)])
        candidate = arm(self.tmp, "cand", [manifest("c1", schema_version=2)])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(result["schema_version"], 1)
        volume = result["output_volume"]["baseline"]
        self.assertIsNone(volume["raw_bytes"], volume)
        self.assertIsNone(volume["rtk_bytes"], volume)
        self.assertEqual(volume["displayed_bytes"], 4000, volume)

    def test_version_two_rejects_a_missing_key(self):
        # Unknown must be explicit: a missing field is refused by name.
        record = manifest("b1", schema_version=2)
        del record["output_volume"]["raw_bytes"]
        baseline = arm(self.tmp, "base", [record])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIsNone(result)
        self.assertIn("output_volume.raw_bytes", proc.stderr)

    def test_version_two_rejects_non_null_garbage(self):
        # bools, negatives, floats and strings are refused by field name.
        bad = [("displayed_bytes", True), ("context_mode_bytes", -1),
               ("rtk_bytes", 1.5), ("raw_bytes", "5")]
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        for field, value in bad:
            with self.subTest(field=field, value=value):
                record = manifest("b1", schema_version=2)
                record["output_volume"][field] = value
                baseline = arm(self.tmp, "base", [record])
                proc, result = self.run_measure(baseline, candidate)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIsNone(result)
                self.assertIn(f"output_volume.{field}", proc.stderr)

    def test_volume_totals_propagate_none_and_never_become_zero(self):
        # One unknown run leaves the arm's field unknown — the other
        # run's raw bytes are not summed into an invented number, and no
        # unknown field reads 0.
        baseline = arm(self.tmp, "base", [manifest("b1")])
        candidate = arm(self.tmp, "cand",
                        [self.v2_with_unknowns("c1", raw_bytes=None),
                         manifest("c2", schema_version=2)])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        volume = result["output_volume"]["candidate"]
        self.assertIsNone(volume["raw_bytes"], volume)
        self.assertEqual(volume["displayed_bytes"], 8000, volume)
        self.assertEqual(volume["context_mode_bytes"], 6000, volume)

    def test_routing_totals_propagate_none_too(self):
        # Routing needs the same rule: an unknown Context Mode byte
        # count never becomes 0 routing.
        baseline = arm(self.tmp, "base", [manifest("b1")])
        candidate = arm(self.tmp, "cand",
                        [self.v2_with_unknowns("c1", context_mode_bytes=None),
                         manifest("c2")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        routing = result["routing"]["candidate"]
        self.assertIsNone(routing["context_mode_bytes"], routing)
        self.assertEqual(routing["rtk_bytes"], 2000, routing)

    def test_unknown_versus_known_volume_compares_unsupported_and_names_the_field(self):
        # Baseline knows raw_bytes, candidate does not: that field's
        # comparison is unsupported — it names the field and carries no
        # numeric delta — while known fields still compare by their real
        # numbers (the usage comparison's rule, mirrored).
        baseline = arm(self.tmp, "base", [manifest("b1")])
        candidate = arm(self.tmp, "cand",
                        [self.v2_with_unknowns("c1", raw_bytes=None),
                         manifest("c2")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        comparison = result["output_volume"]["comparison"]
        entry = comparison["raw_bytes"]
        self.assertTrue(entry["unknown"], entry)
        self.assertEqual(entry["unknown_fields"], ["raw_bytes"], entry)
        self.assertNotIn("delta_bytes", entry, entry)
        self.assertNotIn("baseline_bytes", entry, entry)
        known = comparison["displayed_bytes"]
        self.assertFalse(known["unknown"], known)
        self.assertEqual(known["baseline_bytes"], 4000, known)
        self.assertEqual(known["candidate_bytes"], 8000, known)
        self.assertEqual(known["delta_bytes"], 4000, known)

    def test_all_known_volume_output_is_byte_identical_to_version_one(self):
        # The version-1 report is pinned byte-for-byte: version 2 may
        # not change a single byte when every volume is known, and a
        # version-2 rendering of the same known numbers reports exactly
        # the same bytes.
        b1, b2, c1 = self.golden_arms()
        proc, result = self.run_measure(arm(self.tmp, "base", [b1, b2]),
                                        arm(self.tmp, "cand", [c1]))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.output.read_text(), GOLDEN_KNOWN_VOLUME_REPORT)
        for record in (b1, b2, c1):
            record["schema_version"] = 2
        second = self.root / "second.json"
        proc = measure(arm(self.tmp, "base-v2", [b1, b2]),
                       arm(self.tmp, "cand-v2", [c1]), second)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(second.read_text(), GOLDEN_KNOWN_VOLUME_REPORT)

    def test_a_mixed_v1_v2_arm_sums_the_known_fields(self):
        # Version-1 integers count as known: a mixed arm sums them with
        # the version-2 integers and stays unknown only where a null is.
        v1 = manifest("b1")
        v2 = self.v2_with_unknowns("b2", rtk_bytes=None)
        baseline = arm(self.tmp, "base", [v1, v2])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        proc, result = self.run_measure(baseline, candidate)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        volume = result["output_volume"]["baseline"]
        self.assertEqual(volume["raw_bytes"], 20000, volume)
        self.assertEqual(volume["displayed_bytes"], 8000, volume)
        self.assertIsNone(volume["rtk_bytes"], volume)


class DeterminismTests(MeasureTestCase):
    def test_the_same_arms_produce_byte_identical_output(self):
        baseline = arm(self.tmp, "base", [manifest("b1"), manifest("b2")])
        candidate = arm(self.tmp, "cand", [manifest("c1")])
        first = self.root / "first.json"
        second = self.root / "second.json"
        proc1 = measure(baseline, candidate, first)
        proc2 = measure(baseline, candidate, second)
        self.assertEqual((proc1.returncode, proc2.returncode), (0, 0))
        self.assertEqual(first.read_bytes(), second.read_bytes())
        # And nothing of the measuring process (no timestamp of its own)
        # leaks into the result.
        result = json.loads(first.read_text())
        self.assertNotIn("generated_at", result)
        self.assertNotIn("measured_at", result)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
