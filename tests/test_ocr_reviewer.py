"""Stage 5 Task 8a: the OCR reviewer core — offline prepare, run, normalize.

Every run-path test drives a FAKE `ocr` executable (a script emitting
recorded, sanitized JSON shapes; ``tests/fixtures/ocr/fake_ocr.py``); the only
real-`ocr` invocations anywhere in this task are the offline ones that make no
LLM call (`--version`, `--help`, `--preview` on a scratch repo), and none of
them runs in this suite. No test reads the OCR api_key or
`~/.opencodereview/sessions`; the credential test uses its own synthetic
config marker. The one exception is the gated live canary (Task 8c,
``LiveOcrCanaryTests``): WRITTEN, never run in any suite, it alone reads the
user's real api_key — in-process, inside its gated body, only to grep for it,
never printing it. The qualified shapes and the OCR version they were recorded
from live in `tests/fixtures/ocr/QUALIFICATION.md`.
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper modules are plain top-level modules, importable however
# this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from host_only import outer_host_reason

from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.contract import (RoleReportError, read_review_result,
                                   validate_role_report)
from agent_harness.folder import REF_PREFIX, Folder

try:  # Task 8a adds the module; keep the import failure readable at RED
    from agent_harness.plugins.ocr import reviewers
except ImportError as missing:  # pragma: no cover - the RED state only
    reviewers = missing

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ocr"
#: Exactly the version-1 OCR review result keys (a schema separate from the
#: Pi version-2 report: no spec verdict is ever fabricated from findings).
#: Task 8d adds ``usage`` — the summary tokens and manifest elapsed time.
RESULT_KEYS = {"backend", "model", "reviewed_base", "reviewed_head", "reviewed_tree",
               "complete", "coverage", "findings", "usage", "quality_verdict",
               "artifacts", "failure"}
#: The recorded live success shape: the sanitized raw JSON of the approved
#: 2026-11-09 live canary (OCR v1.13.6, two runs) — Task 8d's fixture.
LIVE_FIXTURE = "live_open-code-review_v1.13.6_891df1b6_darwin_arm64.json"


def live_document():
    """A fresh copy of the recorded live result document (never mutated
    in place: every variant test derives its own copy)."""
    return json.loads((FIXTURES / LIVE_FIXTURE).read_text())


def install_fake_ocr(directory, *, result="result_complete.json",
                     preview=("app.py", "new_module.py"), mode="ok"):
    """Install 8a's fake `ocr` binary in `directory`, serving the recorded
    result document (a fixture name or an already-built dict) and preview
    file set — the controlled world every Task 8b wiring test reuses. Still
    no LLM call and no credential anywhere."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / "ocr"
    shutil.copyfile(FIXTURES / "fake_ocr.py", binary)
    binary.chmod(0o755)
    (directory / "mode").write_text(mode + "\n")
    (directory / "preview.json").write_text(
        json.dumps(reviewable_preview(list(preview)), indent=2) + "\n")
    document = ((FIXTURES / result).read_text() if isinstance(result, str)
                else json.dumps(result, indent=2) + "\n")
    (directory / "result.json").write_text(document)
    return binary


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


def reviewable_preview(paths, **extra):
    """A preview document in the qualified shape, every named file reviewable."""
    files = [{"path": path, "status": "modified", "insertions": 2, "deletions": 1,
              "will_review": True} for path in paths]
    return {"files": files, "total_insertions": 2 * len(files),
            "total_deletions": len(files), "total_files": len(files),
            "reviewable_count": len(files), "excluded_count": 0, **extra}


class OcrWorld(unittest.TestCase):
    """A scratch user repository with a real review evidence package, plus a
    fake `ocr` binary the tests fully control."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "app.py").write_text("def run():\n    return 0\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")
        # The fake binary: copied from the fixture, driven by mode/preview/result
        # files beside it, recording every invocation's argv and environment.
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.ocr = self.bin_dir / "ocr"
        shutil.copyfile(FIXTURES / "fake_ocr.py", self.ocr)
        self.ocr.chmod(0o755)
        self.set_mode("ok")
        self.write_preview(reviewable_preview(["app.py", "new_module.py"]))
        self.write_result(json.loads((FIXTURES / "result_complete.json").read_text()))
        self.cfg = Config()
        self.cfg.ocr_bin = str(self.ocr)
        self.package = self.make_package()

    # -- world builders --------------------------------------------------

    def set_mode(self, mode):
        (self.bin_dir / "mode").write_text(mode + "\n")

    def write_preview(self, document):
        (self.bin_dir / "preview.json").write_text(json.dumps(document, indent=2) + "\n")

    def write_preview_rule(self, document):
        """The preview the fake serves when invoked WITH `--rule` (the
        harness always passes its merged include-all rule): how a test shows
        a file excluded without the rule but reviewable with it."""
        (self.bin_dir / "preview_rule.json").write_text(json.dumps(document, indent=2) + "\n")

    def write_result(self, document):
        (self.bin_dir / "result.json").write_text(json.dumps(document, indent=2) + "\n")

    def snapshot(self, ref, message, since=None):
        return Folder(self.repo).snapshot(f"{REF_PREFIX}/t/{ref}", message,
                                           self.root / "snap", since=since)

    def make_package(self):
        """A real evidence package: parent snapshot P, then sibling children
        A (the reviewed head) and B — A's git parent is the initial commit,
        NOT P, so merge-base(P, A) in the user's repository is the initial
        commit. Only a synthetic parent chain reviews the exact P→A trees."""
        folder = Folder(self.repo)
        parent = self.snapshot("base", "parent snapshot")
        # Different content LENGTHS on every rewrite: git's stat-only index
        # check can miss a same-size rewrite whose mtime lands in the same
        # filesystem timestamp tick, which would silently drop the file from
        # the snapshot diff (a fixture race, never production behavior).
        (self.repo / "app.py").write_text("def run():\n    return 1234\n")
        (self.repo / "new_module.py").write_text("VALUE = 2\n")
        head = self.snapshot("head", "reviewed snapshot", since=parent)
        # A sibling child of P with a different change (never reviewed).
        (self.repo / "app.py").write_text("def run():\n    return 0\n")
        (self.repo / "new_module.py").unlink()
        self.snapshot("sibling", "sibling snapshot", since=parent)
        return {"folder": str(self.repo), "base": parent, "head": head,
                "approved_spec": {"path": "/approved/spec.md",
                                  "text": "# Approved spec\nAdd new_module.VALUE.",
                                  "sha256": "0" * 64},
                "task": {"title": "Add VALUE", "task": "Add new_module with VALUE",
                         "acceptance": "the module defines VALUE",
                         "checks": ["python3 -m unittest tests.test_app"]},
                "execution_evidence": [{
                    "call_id": "call0001", "checks_passed": True,
                    "harness_checks": [{"command": "python3 -m unittest tests.test_app",
                                        "exit_code": 0, "passed": True, "timed_out": False}],
                    "check_provenance": {"tree": folder.tree(head)},
                    "applies_to_review_head": True, "applicability": "current"}],
                "implementer_report": {"summary": "added new_module", "complete": True}}

    def prepare(self, package=None):
        return reviewers.prepare_ocr_review(package or self.package, self.cfg,
                                            self.root / "scratch")

    def expected(self, prepared=None, **overrides):
        """The normalize context: the reviewed snapshots, the current package
        head's tree, the changed files and the pinned artifacts."""
        if prepared is None:
            package = self.package
            values = {"reviewed_base": package["base"], "reviewed_head": package["head"],
                      "reviewed_tree": Folder(self.repo).tree(package["head"]),
                      "current_tree": Folder(self.repo).tree(package["head"]),
                      "changed_files": ["app.py", "new_module.py"], "model": "glm-5.3",
                      "artifacts": {"raw_output": str(self.root / "scratch" / "result.json")}}
        else:
            pkg, ident = prepared["package"], prepared["identity"]
            values = {"reviewed_base": pkg["base"], "reviewed_head": pkg["head"],
                      "reviewed_tree": pkg["head_tree"], "current_tree": pkg["head_tree"],
                      "changed_files": pkg["changed_files"], "model": ident["model"],
                      "artifacts": {"raw_output": prepared["scratch"]["output_file"],
                                    "background_file": prepared["scratch"]["background_file"]}}
        values.update(overrides)
        return values

    def run_record(self, document="result_complete.json", exit_code=0, timed_out=False,
                   **extra):
        record = {"backend": "ocr", "argv": [str(self.ocr), "review"],
                  "exit_code": exit_code, "timed_out": timed_out,
                  "elapsed_seconds": 1.0, "output_file": str(self.root / "out.json"),
                  "document": json.loads((FIXTURES / document).read_text())
                  if isinstance(document, str) else document,
                  "stderr_tail": "", "session_dir": str(self.root / "home"
                                                        / ".opencodereview" / "sessions")}
        record.update(extra)
        return record

    def seen(self):
        """What the fake binary recorded: one {argv, env} per invocation."""
        entries = []
        for line in (self.bin_dir / "seen.jsonl").read_text().splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries

    # -- configuration ---------------------------------------------------

    def test_legacy_backend_and_ocr_settings_validate(self):
        defaults = Config()
        self.assertEqual(defaults.review_backend, "pi")
        self.assertEqual((defaults.ocr_provider, defaults.ocr_model, defaults.ocr_effort),
                         ("z-ai-coding", "glm-5.3", "high"))
        self.assertGreater(defaults.ocr_timeout_minutes, 0)
        self.assertGreaterEqual(defaults.ocr_token_budget, 0)
        for name, value in (("review_backend", "codex"), ("ocr_effort", "xhigh"),
                            ("ocr_timeout_minutes", 0), ("ocr_token_budget", -1),
                            ("ocr_bin", "../escape"), ("ocr_model", "glm 5.3")):
            with self.subTest(setting=name):
                broken = Config()
                setattr(broken, name, value)
                with self.assertRaises(ValueError):
                    self.validate(broken)

    def validate(self, cfg):
        # The loader's checks, applied to an in-memory config (the file merely
        # feeds the constructor; validation is what the tests pin).
        text = json.dumps({key: getattr(cfg, key) for key in
                           ("review_backend", "ocr_bin", "ocr_provider", "ocr_model",
                            "ocr_effort", "ocr_timeout_minutes", "ocr_token_budget")})
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "config.json"
            path.write_text(text)
            Config.load(path)

    def test_config_file_round_trips_the_new_settings(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "config.json"
            cfg = Config()
            cfg.review_backend = "ocr"
            cfg.ocr_timeout_minutes = 20
            cfg.ocr_token_budget = 250000
            cfg.save(path)
            loaded = Config.load(path)
            self.assertEqual((loaded.review_backend, loaded.ocr_timeout_minutes,
                              loaded.ocr_token_budget), ("ocr", 20, 250000))

    # -- the six plan tests ----------------------------------------------

    def test_snapshot_siblings_review_exact_trees(self):
        package, folder = self.package, Folder(self.repo)
        # The pair really is sibling-shaped: A's git ancestry never crosses P.
        self.assertNotEqual(git(self.repo, "merge-base", package["base"], package["head"]),
                            package["base"])
        prepared = self.prepare()
        self.assertEqual(prepared["blocked"], [], prepared.get("blocked"))
        scratch = Path(prepared["scratch"]["repo"])
        base, head = prepared["scratch"]["base"], prepared["scratch"]["head"]
        # A synthetic parent chain whose trees are EXACTLY the package trees.
        self.assertEqual(git(scratch, "rev-parse", f"{base}^{{tree}}"),
                         folder.tree(package["base"]))
        self.assertEqual(git(scratch, "rev-parse", f"{head}^{{tree}}"),
                         folder.tree(package["head"]))
        self.assertEqual(git(scratch, "merge-base", base, head), base)
        self.assertEqual(git(scratch, "diff", "--name-only", base, head).split(),
                         ["app.py", "new_module.py"])
        # The mapping back to the original snapshot ids is recorded, and the
        # preview never pointed at the user's repository.
        mapping = prepared["scratch"]["mapping"]
        self.assertEqual(mapping, {base: package["base"], head: package["head"]})
        preview = next(entry for entry in self.seen() if "--preview" in entry["argv"])
        self.assertIn(str(scratch), preview["argv"])
        self.assertNotIn(str(self.repo), preview["argv"])
        self.assertNotIn(package["base"], preview["argv"])

    def test_missing_or_excluded_changed_file_blocks(self):
        # An excluded changed file (a real OCR exclusion reason) blocks.
        preview = reviewable_preview(["app.py", "new_module.py"])
        preview["files"][1]["will_review"] = False
        preview["files"][1]["exclude_reason"] = "unsupported_ext"
        preview["reviewable_count"], preview["excluded_count"] = 1, 1
        self.write_preview(preview)
        prepared = self.prepare()
        self.assertEqual([reason for reason in prepared["blocked"]
                          if "new_module.py" in reason and "unsupported_ext" in reason],
                         prepared["blocked"][:1])
        self.assertTrue(prepared["blocked"])
        # A changed file missing from the preview blocks too.
        self.write_preview(reviewable_preview(["app.py"]))
        prepared = self.prepare()
        self.assertTrue(any("new_module.py" in reason and "missing" in reason
                            for reason in prepared["blocked"]), prepared["blocked"])
        # And a file the preview names that the package diff does not change.
        self.write_preview(reviewable_preview(["app.py", "new_module.py", "phantom.py"]))
        prepared = self.prepare()
        self.assertTrue(any("phantom.py" in reason for reason in prepared["blocked"]),
                        prepared["blocked"])

    def test_zero_exit_with_partial_budget_results_blocks(self):
        raw = self.run_record(document="result_budget_partial.json", exit_code=0)
        result = reviewers.normalize_ocr_result(raw, self.expected())
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "budget")
        self.assertEqual(result["quality_verdict"], "unknown")
        # Exit zero with no comments never reads as a completed review.

    def test_changed_tree_invalidates_review(self):
        raw = self.run_record(document="result_complete.json")
        result = reviewers.normalize_ocr_result(
            raw, self.expected(current_tree="f" * 40))
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "tree_changed")

    def test_severity_mapping_preserves_blockers(self):
        raw = self.run_record(document="result_with_findings.json")
        result = reviewers.normalize_ocr_result(raw, self.expected())
        self.assertEqual([finding["severity"] for finding in result["findings"]],
                         ["critical", "important", "minor", "minor"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["quality_verdict"], "fail")  # blockers preserved
        # An unmapped severity is rejected, never guessed.
        bad = json.loads((FIXTURES / "result_with_findings.json").read_text())
        bad["comments"][0]["severity"] = "catastrophic"
        with self.assertRaises(ValueError):
            reviewers.normalize_ocr_result(self.run_record(document=bad),
                                           self.expected())
        # Malformed line ranges are rejected too.
        for mutate in ({"start_line": 10, "end_line": 2}, {"start_line": "many"},
                       {"start_line": -1}, {"start_line": 0, "end_line": 5}):
            with self.subTest(range=mutate):
                bad = json.loads((FIXTURES / "result_with_findings.json").read_text())
                bad["comments"][1].update(mutate)
                if "end_line" not in mutate:
                    bad["comments"][1].pop("end_line", None)
                with self.assertRaises(ValueError):
                    reviewers.normalize_ocr_result(self.run_record(document=bad),
                                                   self.expected())

    def test_a_line_zero_finding_is_file_level(self):
        """OCR marks a file-level comment with start_line 0 (reviews 75ec957af0be,
        75697c52efe5): kept as a finding without a line, not a refused result."""
        for mutate in ({"start_line": 0, "end_line": 0}, {"start_line": 0}):
            with self.subTest(range=mutate):
                doc = json.loads((FIXTURES / "result_with_findings.json").read_text())
                doc["comments"][1].update(mutate)
                if "end_line" not in mutate:
                    doc["comments"][1].pop("end_line", None)
                result = reviewers.normalize_ocr_result(self.run_record(document=doc),
                                                        self.expected())
                self.assertEqual((result["findings"][1]["line_start"],
                                  result["findings"][1]["line_end"]), (None, None))
                self.assertEqual(len(result["findings"]), 4)

    def test_no_findings_does_not_fabricate_specification_acceptance(self):
        raw = self.run_record(document="result_complete.json")
        result = reviewers.normalize_ocr_result(raw, self.expected())
        self.assertTrue(result["complete"])
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["quality_verdict"], "pass")
        # Exactly the version-1 keys: no spec verdict exists to fabricate —
        # specification fulfilment stays a separate manager acceptance record.
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertNotIn("spec_verdict", result)
        self.assertFalse([key for key in result if "spec" in key])

    # -- the offline round trip and its safety properties -----------------

    def test_the_offline_round_trip_produces_a_version_one_result(self):
        prepared = self.prepare()
        self.assertEqual(prepared["blocked"], [])
        run = reviewers.run_ocr_review(prepared)
        self.assertEqual(run["exit_code"], 0)
        self.assertTrue(Path(run["output_file"]).is_file())
        self.assertEqual(run["document"]["session_id"], "synthetic-0001")
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result["backend"], "ocr")
        self.assertTrue(result["complete"])
        self.assertEqual(result["artifacts"]["raw_output"], run["output_file"])
        # The run pinned the identity flags the manager configured.
        review = next(entry for entry in self.seen()
                      if "review" in entry["argv"] and "--preview" not in entry["argv"])
        for flag, value in (("--provider", "z-ai-coding"), ("--model", "glm-5.3"),
                            ("--effort", "high"), ("--audience", "agent"),
                            ("--format", "json")):
            self.assertEqual(review["argv"][review["argv"].index(flag) + 1], value)

    def test_prepare_and_run_leave_the_users_repository_untouched(self):
        before = self.repository_state()

        def unchanged():
            self.assertEqual(self.repository_state(), before)

        prepared = self.prepare()
        unchanged()
        reviewers.run_ocr_review(prepared)
        unchanged()
        reviewers.normalize_ocr_result(
            reviewers.run_ocr_review(self.prepare()), self.expected())
        unchanged()

    def repository_state(self):
        """Every ref, HEAD and the index, byte-identical: names, modes, hashes."""
        state = {"HEAD": self.digest(self.repo / ".git" / "HEAD"),
                 "refs": {str(path.relative_to(self.repo / ".git")): self.digest(path)
                          for path in sorted((self.repo / ".git" / "refs").rglob("*"))
                          if path.is_file()},
                 "index": self.digest(self.repo / ".git" / "index")}
        packed = self.repo / ".git" / "packed-refs"
        if packed.exists():
            state["packed-refs"] = self.digest(packed)
        return state

    @staticmethod
    def digest(path):
        if not path.exists():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_no_credentials_appear_in_any_record_or_artifact(self):
        marker = "sk-ocr-marker-0123456789abcdef"
        config_home = self.root / "credentials-home"
        (config_home / ".opencodereview").mkdir(parents=True)
        config = config_home / ".opencodereview" / "config.json"
        config.write_text(json.dumps({"provider": "z-ai-coding",
                                      "providers": {"z-ai-coding":
                                                    {"api_key": marker}}}) + "\n")
        with mock.patch.object(reviewers, "ocr_config_source", return_value=config):
            prepared = self.prepare()
            run = reviewers.run_ocr_review(prepared)
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        # The scratch copy exists for OCR itself (mode 0600, byte-identical)...
        copy = Path(run["session_dir"]).parent / "config.json"
        self.assertEqual(copy.read_bytes(), config.read_bytes())
        self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o600)
        # ...and no harness record or artifact carries the credential.
        texts = [json.dumps(prepared), json.dumps(run), json.dumps(result)]
        for path in [prepared["scratch"]["background_file"], run["output_file"],
                     Path(prepared["scratch"]["root"]) / "prepare.json",
                     Path(prepared["scratch"]["root"]) / "preview.json"]:
            texts.append(Path(path).read_text())
        for text in texts:
            self.assertNotIn(marker, text)
        self.assertIn("by reference", prepared["identity"]["credentials"])

    def test_the_session_dir_is_inside_the_scratch(self):
        prepared = self.prepare()
        run = reviewers.run_ocr_review(prepared)
        scratch_root = Path(prepared["scratch"]["root"]).resolve()
        session_dir = Path(run["session_dir"]).resolve()
        self.assertTrue(scratch_root in session_dir.parents)
        review = next(entry for entry in self.seen()
                      if "review" in entry["argv"] and "--preview" not in entry["argv"])
        # OCR resolves its state from $HOME (no flag or dedicated env var
        # exists), so the run points HOME at the scratch home...
        self.assertEqual(Path(review["env"]["HOME"]).resolve(),
                         Path(prepared["scratch"]["home"]).resolve())
        # ...and no LLM endpoint override or telemetry leaks in from outside.
        self.assertFalse([key for key in review["env"] if key.startswith("OCR_LLM_")])
        self.assertNotIn("OCR_ENABLE_TELEMETRY", review["env"])
        self.assertEqual(review["env"].get("OCR_NO_UPDATE"), "1")

    def test_run_refuses_a_blocked_preparation(self):
        preview = reviewable_preview(["app.py", "new_module.py"])
        preview["files"][1]["will_review"] = False
        preview["files"][1]["exclude_reason"] = "unsupported_ext"
        self.write_preview(preview)
        prepared = self.prepare()
        self.assertTrue(prepared["blocked"])
        with self.assertRaises(ValueError):
            reviewers.run_ocr_review(prepared)
        self.assertFalse([entry for entry in self.seen()
                          if "review" in entry["argv"]
                          and "--preview" not in entry["argv"]])

    def test_a_hung_ocr_hits_the_controller_deadline(self):
        self.cfg.ocr_timeout_minutes = 1
        prepared = self.prepare()
        prepared["run"]["deadline_seconds"] = 1  # a controller deadline of 1s
        self.set_mode("sleep")
        run = reviewers.run_ocr_review(prepared)
        self.assertTrue(run["timed_out"])
        self.assertIsNone(run["document"])
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "deadline")

    def test_a_deadline_with_bytes_on_one_stream_stays_serializable(self):
        """TimeoutExpired carries bytes per stream, and a stream can be None
        while the other has output (loop 6bc8b94fee21 crashed on this)."""
        prepared = self.prepare()
        expired = subprocess.TimeoutExpired(["ocr"], 1, output=None, stderr=b"partial \xff err")
        with mock.patch.object(reviewers.subprocess, "run", side_effect=expired):
            run = reviewers.run_ocr_review(prepared)
        self.assertTrue(run["timed_out"])
        self.assertEqual(run["stdout_tail"], "")
        self.assertIn("partial", run["stderr_tail"])
        json.dumps(run)

    def test_an_empty_diff_prepares_without_blockers(self):
        """A stage that changed nothing is reviewed with exactly that
        evidence: an empty changed-file list is valid, not a block."""
        self.write_preview({"files": [], "total_insertions": 0, "total_deletions": 0,
                            "total_files": 0, "reviewable_count": 0, "excluded_count": 0})
        base = self.snapshot("emptybase", "empty base")
        head = self.snapshot("emptyhead", "same tree", since=base)
        prepared = reviewers.prepare_ocr_review(
            {**self.package, "base": base, "head": head}, self.cfg,
            self.root / "scratch2")
        self.assertEqual(prepared["blocked"], [])
        self.assertEqual(prepared["package"]["changed_files"], [])
        self.assertEqual(prepared["package"]["base_tree"],
                         prepared["package"]["head_tree"])

    def test_the_background_file_carries_the_controller_evidence(self):
        prepared = self.prepare()
        text = Path(prepared["scratch"]["background_file"]).read_text()
        self.assertIn("Add new_module with VALUE", text)
        self.assertIn("python3 -m unittest tests.test_app", text)
        self.assertIn("exit 0", text)
        self.assertIn("# Approved spec", text)

    def test_identity_pins_the_effective_binary_and_settings(self):
        prepared = self.prepare()
        identity = prepared["identity"]
        self.assertEqual(identity["provider"], "z-ai-coding")
        self.assertEqual(identity["model"], "glm-5.3")
        self.assertEqual(identity["effort"], "high")
        self.assertIn("1.13.6", identity["version"])
        self.assertEqual(identity["realpath"], str(self.ocr.resolve()))
        # The rules entry pins the merged include-all rule file by content
        # hash (OcrIncludeRuleTests covers the merge itself); the tools stay
        # the embedded read-only set.
        self.assertEqual(identity["rules"]["label"], "rules")
        self.assertIn("sha256", identity["rules"])
        self.assertEqual(identity["tools"]["source"], "embedded")
        self.assertIn("read-only", identity["tools"]["note"])

    def test_pi_reports_stay_readable_and_ocr_results_stay_a_separate_schema(self):
        pi_report = json.dumps({
            "summary": "reviewed", "complete": True, "status": "done",
            "report_version": "2", "role": "task_review", "questions": [],
            "checks": [{"command": "ls", "passed": True, "evidence": "ok"}],
            "risks": "none", "spec_verdict": "pass", "quality_verdict": "pass",
            "reviewed_base": "b" * 40, "reviewed_head": "h" * 40, "findings": []})
        self.assertEqual(validate_role_report(pi_report, "task_review")["spec_verdict"],
                         "pass")
        result = reviewers.normalize_ocr_result(self.run_record(), self.expected())
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertFalse(set(result) & {"report_version", "role", "status",
                                        "spec_verdict"})

    # -- Task 8b carry-overs: failure-shaped hints, flagged comments --------

    def test_budget_and_timeout_warnings_need_failure_shaped_phrasings(self):
        # 8a review carry-over: a warning that merely mentions "budget" or
        # "timeout" is advisory; only failure-shaped phrasings (or the
        # explicit token_budget_reached flag) hold a completed review.
        document = json.loads((FIXTURES / "result_complete.json").read_text())
        document["warnings"] = ["budget note: 1200 tokens remain for this review"]
        result = reviewers.normalize_ocr_result(self.run_record(document=document),
                                                 self.expected())
        self.assertTrue(result["complete"], result["failure"])
        self.assertIsNone(result["failure"])
        for warning, kind in (
                ("token budget exhausted; partial results are published", "budget"),
                ("the review timed out after 60 seconds", "timeout")):
            with self.subTest(warning=warning):
                document["warnings"] = [warning]
                result = reviewers.normalize_ocr_result(
                    self.run_record(document=document), self.expected())
                self.assertFalse(result["complete"])
                self.assertEqual(result["failure"]["kind"], kind)

    def test_findings_flag_comments_outside_the_changed_set(self):
        # 8a review carry-over: the preview proves the reviewed file set, so a
        # comment on a file outside the changed set is flagged as such — kept
        # with its severity, never silently dropped or passed as in-range.
        bad = json.loads((FIXTURES / "result_with_findings.json").read_text())
        bad["comments"][2]["path"] = "unrelated_file.py"
        result = reviewers.normalize_ocr_result(self.run_record(document=bad),
                                                 self.expected())
        flagged = [finding for finding in result["findings"]
                   if finding.get("outside_changed_files")]
        self.assertEqual([finding["file"] for finding in flagged],
                         ["unrelated_file.py"])
        self.assertEqual(flagged[0]["severity"], "minor")  # the mapping survives

    # -- Task 8b: the controller entry and its artifacts -------------------

    def run_backend_review(self, package=None, ident="backend01", **overrides):
        return reviewers.run_review(package or self.package, self.cfg,
                                    self.root / "scratch-backend",
                                    artifacts_dir=self.root / "artifacts",
                                    ident=ident, **overrides)

    def test_a_complete_result_is_reviewed_and_artifacts_land_beside_the_package(self):
        record = self.run_backend_review()
        self.assertEqual((record["backend"], record["status"]), ("ocr", "reviewed"))
        result = record["result"]
        self.assertTrue(result["complete"])
        self.assertEqual(result["quality_verdict"], "pass")
        run_path = self.root / "artifacts" / "backend01.ocr-run.json"
        result_path = self.root / "artifacts" / "backend01.ocr-result.json"
        self.assertEqual(record["artifacts"],
                         {"run_record": str(run_path), "result_record": str(result_path)})
        self.assertEqual(json.loads(result_path.read_text()), result)
        self.assertEqual(json.loads(run_path.read_text())["exit_code"], 0)
        self.assertEqual(result["artifacts"]["run_record"], str(run_path))

    def test_a_review_that_deletes_a_file_completes(self):
        # 6d: removing a shim left the review "incomplete": the deleted file
        # was in neither completed nor reused coverage.
        parent = self.snapshot("dbase", "parent")
        (self.repo / "app.py").unlink()
        (self.repo / "new_module.py").write_text("VALUE = 2\n")
        head = self.snapshot("dhead", "deletes app.py", since=parent)
        package = {**self.package, "base": parent, "head": head}
        preview = reviewable_preview(["app.py", "new_module.py"])
        preview["files"][0].update(will_review=False, exclude_reason="deleted", status="deleted")
        self.write_preview(preview)
        self.write_preview_rule(preview)
        self.write_result({"summary": {"total_files": 1, "completed_files": 1},
                           "coverage": {"new_module.py": "completed"}, "comments": []})
        record = self.run_backend_review(package)
        self.assertTrue(record["result"]["complete"], record["result"].get("failure"))

    def test_blocking_findings_are_reviewed_not_held(self):
        self.write_result(json.loads((FIXTURES / "result_with_findings.json").read_text()))
        record = self.run_backend_review()
        self.assertEqual(record["status"], "reviewed")
        self.assertEqual(record["result"]["quality_verdict"], "fail")
        self.assertTrue(record["result"]["complete"])

    def test_unknown_completeness_is_held(self):
        self.write_result(json.loads((FIXTURES / "result_unknown_coverage.json").read_text()))
        record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertFalse(record["result"]["complete"])
        self.assertEqual(record["result"]["failure"]["kind"], "unknown_coverage")

    def test_a_tree_changed_during_the_run_invalidates_the_review(self):
        real_run = reviewers.run_ocr_review

        def edit_mid_run(prepared):
            (self.repo / "app.py").write_text("def run():\n    return 99\n")
            return real_run(prepared)

        with mock.patch.object(reviewers, "run_ocr_review", side_effect=edit_mid_run):
            record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertEqual(record["result"]["failure"]["kind"], "tree_changed")

    def test_a_blocked_preparation_is_held_never_raised(self):
        self.write_preview(reviewable_preview(["app.py"]))  # new_module.py missing
        record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertEqual(record["result"]["failure"]["kind"], "blocked")
        self.assertIn("new_module.py", record["result"]["failure"]["message"])
        self.assertIsNone(record["run"])

    def test_the_fake_ocr_runs_under_the_plain_name_from_path(self):
        # The production spelling: ocr_bin stays the validated plain name and
        # the binary is resolved through PATH, exactly as a real install is.
        cfg = Config()
        cfg.ocr_bin = "ocr"
        with mock.patch.dict(os.environ,
                             {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            prepared = reviewers.prepare_ocr_review(self.package, cfg,
                                                    self.root / "scratch-plain")
            run = reviewers.run_ocr_review(prepared)
        self.assertEqual(prepared["blocked"], [])
        self.assertEqual(run["exit_code"], 0)
        self.assertEqual(prepared["identity"]["bin"], "ocr")


class OcrIncludeRuleTests(OcrWorld):
    """The Stage 5 fix (`docs/plans/specs/s5-fix-ocr-default-excludes.md`):
    OCR's default path exclusions mark changed test files `will_review:
    false, exclude_reason: "default_path"` (found by the approved live Part
    A1), so with TDD nearly every change would block the review. The fix:
    `prepare_ocr_review` always writes a scratch rule file that includes
    every path (`{"include": ["**/*"]}`) — merging, never modifying, a
    configured user rule file — and passes it with `--rule` to both the
    preview and the run. The changed-file verification stays strict: a file
    still excluded after the rule (an explicit user `exclude`, a binary OCR
    cannot review) keeps blocking with its reason."""

    @staticmethod
    def rule_path_of(argv):
        """The path one recorded invocation passed with `--rule`."""
        assert "--rule" in argv, argv
        return Path(argv[argv.index("--rule") + 1])

    def test_the_include_all_rule_is_passed_to_preview_and_review(self):
        prepared = self.prepare()
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        rule = Path(prepared["scratch"]["rule_file"])
        self.assertTrue(rule.is_file())
        self.assertIn("**/*", json.loads(rule.read_text())["include"])
        # the preview invocation carried exactly that rule file...
        preview = next(entry for entry in self.seen() if "--preview" in entry["argv"])
        self.assertEqual(self.rule_path_of(preview["argv"]), rule)
        # ...and so does the pinned review run, before and during the run
        self.assertEqual(self.rule_path_of(prepared["run"]["argv"]), rule)
        reviewers.run_ocr_review(prepared)
        review = next(entry for entry in self.seen()
                      if "review" in entry["argv"] and "--preview" not in entry["argv"])
        self.assertEqual(self.rule_path_of(review["argv"]), rule)

    def test_the_identity_pins_the_merged_rule_file_by_hash(self):
        prepared = self.prepare()
        rules = prepared["identity"]["rules"]
        self.assertEqual(rules["label"], "rules")
        self.assertEqual(rules["source"], prepared["scratch"]["rule_file"])
        self.assertEqual(rules["sha256"],
                         hashlib.sha256(Path(rules["source"]).read_bytes()).hexdigest())
        self.assertNotIn("merged_from", rules)  # no user rule file was configured

    def test_a_user_rule_file_is_merged_and_never_modified(self):
        user = self.root / "user-rule.json"
        user.write_text(json.dumps({"include": ["src/**"], "severity": "critical"},
                                   indent=2) + "\n")
        before = user.read_bytes()
        self.cfg.ocr_rule_file = str(user)
        prepared = self.prepare()
        merged = json.loads(Path(prepared["scratch"]["rule_file"]).read_text())
        # the user's content is kept and its include extended with **/*
        self.assertEqual(merged["severity"], "critical")
        self.assertEqual(merged["include"], ["src/**", "**/*"])
        # the user's file itself is never modified
        self.assertEqual(user.read_bytes(), before)
        rules = prepared["identity"]["rules"]
        self.assertEqual(rules["merged_from"], str(user))
        self.assertEqual(rules["sha256"],
                         hashlib.sha256(Path(rules["source"]).read_bytes()).hexdigest())
        # an include that already covers everything is not duplicated
        user.write_text(json.dumps({"include": ["**/*", "src/**"]}) + "\n")
        prepared = self.prepare()
        self.assertEqual(json.loads(Path(prepared["scratch"]["rule_file"]).read_text())
                         ["include"], ["**/*", "src/**"])

    def test_a_malformed_user_rule_file_is_refused(self):
        for broken in ("not json", "[]", '{"include": "src/**"}'):
            with self.subTest(rule=broken):
                user = self.root / "broken-rule.json"
                user.write_text(broken)
                self.cfg.ocr_rule_file = str(user)
                with self.assertRaises(ValueError):
                    self.prepare()

    def test_a_changed_test_file_is_reviewable_with_the_include_rule(self):
        # The live Part A1 finding: a changed test file was marked
        # will_review false / default_path and blocked the review. The fake
        # serves that excluded preview only WITHOUT --rule; with the merged
        # include rule the test file is reviewable and nothing blocks.
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_app.py").write_text(
            "def test_run():\n    assert True\n")
        head = self.snapshot("testhead", "a test file changes",
                             since=self.package["base"])
        package = {**self.package, "head": head}
        excluded = reviewable_preview(["tests/test_app.py"])
        excluded["files"][0]["will_review"] = False
        excluded["files"][0]["exclude_reason"] = "default_path"
        excluded["reviewable_count"], excluded["excluded_count"] = 0, 1
        self.write_preview(excluded)
        self.write_preview_rule(reviewable_preview(["tests/test_app.py"]))
        # the counterfactual, straight from the fake binary: without --rule
        # the changed test file is excluded (default_path)...
        plain = subprocess.run([str(self.ocr), "review", "--preview", "--format", "json"],
                               capture_output=True, text=True, timeout=60)
        self.assertFalse(json.loads(plain.stdout)["files"][0]["will_review"])
        # ...and with the rule prepare passes, it is reviewable: no blocker.
        prepared = self.prepare(package)
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        self.assertEqual(prepared["package"]["changed_files"], ["tests/test_app.py"])

    def test_a_still_excluded_changed_file_keeps_blocking_with_its_reason(self):
        # The verification stays strict: the include rule defeats only the
        # DEFAULT path exclusions — a file the preview still excludes (an
        # explicit user exclude, a binary OCR cannot review) blocks with its
        # exclude_reason.
        preview = reviewable_preview(["app.py", "new_module.py"])
        preview["files"][1]["will_review"] = False
        preview["files"][1]["exclude_reason"] = "binary_file"
        preview["reviewable_count"], preview["excluded_count"] = 1, 1
        self.write_preview(preview)
        self.write_preview_rule(preview)
        prepared = self.prepare()
        self.assertTrue(prepared["blocked"])
        self.assertTrue(any("new_module.py" in reason and "binary_file" in reason
                            for reason in prepared["blocked"]), prepared["blocked"])


# -- synthetic OCR session logs (s5-ocr-observed-usage.md) ----------------
#
# OCR 1.13.6 writes one JSON object per line (field ``type``) under the
# scratch ``home/.opencodereview/sessions/<project>/<uuid>.jsonl``. These
# builders follow the qualified event shapes exactly; the numbers mirror the
# two benchmark reviews the spec reproduced from retained artifacts. They are
# fully synthetic — no real OCR session log or ~/Library/Caches content is
# read, copied or committed anywhere.

def session_start(stamp):
    return {"type": "session_start", "timestamp": stamp, "project": "proj"}


def session_request(no, stamp):
    return {"type": "llm_request", "request_no": no, "timestamp": stamp,
            "model": "glm-5.3"}


def session_response(no, stamp, prompt=0, completion=0, cache_read=0,
                     cache_write=0, duration_ms=1000, usage=True):
    event = {"type": "llm_response", "request_no": no, "timestamp": stamp,
             "duration_ms": duration_ms}
    # usage=True (the default) writes the full integer shape; any other value
    # is written verbatim so a test can plant a partial or malformed usage.
    event["usage"] = ({"prompt_tokens": prompt, "completion_tokens": completion,
                       "cache_read_tokens": cache_read,
                       "cache_write_tokens": cache_write}
                      if usage is True else usage)
    return event


def session_error(no, stamp, duration_ms=300002):
    return {"type": "llm_error", "request_no": no, "timestamp": stamp,
            "duration_ms": duration_ms, "error": "provider request timed out"}


def session_end(stamp):
    return {"type": "session_end", "timestamp": stamp}


def ignored_event(kind="tool_call"):
    return {"type": kind, "tool": "code_search", "path": "app.py"}


def write_session_log(directory, lines, name="proj/session.jsonl"):
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines),
                    encoding="utf-8")
    return path


class OcrSessionUsageTests(unittest.TestCase):
    """Stage 5 (`docs/plans/specs/s5-ocr-observed-usage.md`): the public
    `observe_session_usage(session_dir)` sums OCR's per-session JSONL log
    into one usage observation. Exact when `complete` (the sums reconcile
    with OCR's own reported totals), otherwise a LOWER BOUND that excludes
    any request still in flight; a token field not carried by every
    response is unknown (None), never zero or a coerced bool; no input —
    missing, empty, garbage or oversized — ever raises."""

    def test_a_completed_log_sums_every_response(self):
        # candidate-2's shape: every response carries its usage, the session
        # ended, nothing is unfinished — the sums equal OCR's own totals.
        with tempfile.TemporaryDirectory() as tmp:
            write_session_log(tmp, [
                session_start("2026-11-10T09:00:00Z"),
                ignored_event(),
                session_request(1, "2026-11-10T09:00:01Z"),
                session_response(1, "2026-11-10T09:00:10Z", 40000, 8000,
                                 28000, 1000, duration_ms=9000),
                session_request(2, "2026-11-10T09:00:20Z"),
                session_response(2, "2026-11-10T09:00:30Z", 42871, 9192,
                                 29024, 2000, duration_ms=10000),
                ignored_event("review_item_done"),
                session_end("2026-11-10T09:00:31Z")])
            observed = reviewers.observe_session_usage(tmp)
        self.assertEqual(observed, {
            "source": "ocr_session_log", "files": 1, "session_ended": True,
            "complete": True, "requests": 2, "responses": 2, "errors": 0,
            "unfinished_requests": 0, "prompt_tokens": 82871,
            "completion_tokens": 17192, "cache_read_tokens": 57024,
            "cache_write_tokens": 3000, "total_tokens": 100063,
            "response_ms": 19000, "error_ms": 0,
            "first_timestamp": "2026-11-10T09:00:00Z",
            "last_timestamp": "2026-11-10T09:00:31Z"})

    def test_a_killed_log_reports_the_lower_bound(self):
        # candidate-3's shape: no session_end, one trailing llm_request whose
        # response never arrived — the tokens are the observed lower bound.
        prompts = [10502] * 10 + [11058]     # 116078 in total
        completions = [3821] * 10 + [3826]   # 42036
        cache_reads = [7366] * 10 + [7364]   # 81024
        lines = [session_start("2026-11-10T10:00:00Z")]
        for no in range(1, 12):
            lines.append(session_request(no, f"2026-11-10T10:{no:02d}:00Z"))
            lines.append(session_response(no, f"2026-11-10T10:{no:02d}:30Z",
                                          prompts[no - 1], completions[no - 1],
                                          cache_reads[no - 1], 128, 25000))
        lines.append(session_request(12, "2026-11-10T11:01:00Z"))  # in flight
        with tempfile.TemporaryDirectory() as tmp:
            write_session_log(tmp, lines)
            observed = reviewers.observe_session_usage(tmp)
        self.assertFalse(observed["complete"])
        self.assertFalse(observed["session_ended"])
        self.assertEqual((observed["requests"], observed["responses"],
                          observed["errors"], observed["unfinished_requests"]),
                         (12, 11, 0, 1))
        self.assertEqual(observed["prompt_tokens"], 116078)
        self.assertEqual(observed["completion_tokens"], 42036)
        self.assertEqual(observed["cache_read_tokens"], 81024)
        self.assertEqual(observed["cache_write_tokens"], 1408)
        self.assertEqual(observed["total_tokens"], 116078 + 42036)
        self.assertEqual(observed["response_ms"], 11 * 25000)
        self.assertEqual(observed["last_timestamp"], "2026-11-10T11:01:00Z")

    def test_an_llm_error_counts_in_errors_and_error_ms_never_in_tokens(self):
        # candidate-2 also had one llm_error of 300002 ms (a provider request
        # that hit OCR's 300 s per-request timeout and was retried): it is
        # counted, its duration summed, and it never touches the token sums.
        with tempfile.TemporaryDirectory() as tmp:
            write_session_log(tmp, [
                session_start("2026-11-10T09:00:00Z"),
                session_request(1, "2026-11-10T09:00:01Z"),
                session_response(1, "2026-11-10T09:01:00Z", 40000, 8000,
                                 28000, 0, duration_ms=59000),
                session_request(2, "2026-11-10T09:01:01Z"),
                session_error(2, "2026-11-10T09:06:02Z"),
                session_request(3, "2026-11-10T09:06:03Z"),
                session_response(3, "2026-11-10T09:07:00Z", 42871, 9192,
                                 29024, 0, duration_ms=57000),
                session_end("2026-11-10T09:07:01Z")])
            observed = reviewers.observe_session_usage(tmp)
        self.assertEqual((observed["requests"], observed["responses"],
                          observed["errors"], observed["unfinished_requests"]),
                         (3, 2, 1, 0))
        self.assertEqual(observed["error_ms"], 300002)
        self.assertEqual(observed["response_ms"], 59000 + 57000)
        self.assertEqual((observed["prompt_tokens"], observed["completion_tokens"],
                          observed["cache_read_tokens"], observed["total_tokens"]),
                         (82871, 17192, 57024, 100063))
        self.assertTrue(observed["complete"])  # ended, nothing unfinished

    def test_a_response_without_an_integer_usage_field_stays_unknown(self):
        # A token field is the sum only when EVERY response carries a plain
        # integer for it; anything else leaves that field unknown — never a
        # coerced string, float or bool — while the other fields still sum.
        good = {"prompt_tokens": 40000, "completion_tokens": 8000,
                "cache_read_tokens": 28000, "cache_write_tokens": 0}

        def plain(value):
            return isinstance(value, int) and not isinstance(value, bool)

        for bad in ({"prompt_tokens": 42871, "completion_tokens": 9192},
                    {"prompt_tokens": "42871", "completion_tokens": 9192,
                     "cache_read_tokens": 29024, "cache_write_tokens": 0},
                    {"prompt_tokens": True, "completion_tokens": 9192,
                     "cache_read_tokens": 29024, "cache_write_tokens": 0},
                    {"prompt_tokens": 42871.5, "completion_tokens": 9192,
                     "cache_read_tokens": 29024, "cache_write_tokens": 0}):
            with self.subTest(usage=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    write_session_log(tmp, [
                        session_start("2026-11-10T09:00:00Z"),
                        session_request(1, "2026-11-10T09:00:01Z"),
                        session_response(1, "2026-11-10T09:00:10Z", usage=good,
                                         duration_ms=9000),
                        session_request(2, "2026-11-10T09:00:20Z"),
                        session_response(2, "2026-11-10T09:00:30Z", usage=bad,
                                         duration_ms=10000),
                        session_end("2026-11-10T09:00:31Z")])
                    observed = reviewers.observe_session_usage(tmp)
                self.assertEqual(observed["responses"], 2)
                for name in ("prompt_tokens", "completion_tokens",
                             "cache_read_tokens", "cache_write_tokens"):
                    if plain(good.get(name)) and plain(bad.get(name)):
                        # every response carries it: the sum still holds
                        self.assertEqual(observed[name], good[name] + bad[name],
                                         name)
                    else:  # one response does not: unknown, never zero
                        self.assertIsNone(observed[name], name)
                if observed["prompt_tokens"] is not None \
                        and observed["completion_tokens"] is not None:
                    self.assertEqual(observed["total_tokens"],
                                     observed["prompt_tokens"]
                                     + observed["completion_tokens"])
                else:
                    self.assertIsNone(observed["total_tokens"])

    def test_an_llm_request_duration_ms_is_ignored_by_both_duration_sums(self):
        # Only llm_response feeds response_ms and only llm_error feeds
        # error_ms: a request event carrying a duration_ms (a queue/wait
        # time) belongs to neither sum, whatever its value.
        request_with_duration = {"type": "llm_request", "request_no": 2,
                                 "timestamp": "2026-11-10T09:00:20Z",
                                 "duration_ms": 12345}
        with tempfile.TemporaryDirectory() as tmp:
            write_session_log(tmp, [
                session_start("2026-11-10T09:00:00Z"),
                session_request(1, "2026-11-10T09:00:01Z"),
                session_response(1, "2026-11-10T09:00:10Z", 40000, 8000,
                                 28000, 0, duration_ms=9000),
                request_with_duration,
                session_end("2026-11-10T09:00:31Z")])
            observed = reviewers.observe_session_usage(tmp)
        self.assertEqual((observed["requests"], observed["responses"],
                          observed["errors"]), (2, 1, 0))
        self.assertEqual(observed["response_ms"], 9000)
        self.assertEqual(observed["error_ms"], 0)  # the request's 12345 ms never lands here

    def test_no_responses_means_unknown_tokens_never_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_session_log(tmp, [session_start("2026-11-10T09:00:00Z"),
                                    session_request(1, "2026-11-10T09:00:01Z")])
            observed = reviewers.observe_session_usage(tmp)
        self.assertEqual((observed["requests"], observed["responses"],
                          observed["unfinished_requests"]), (1, 0, 1))
        for name in ("prompt_tokens", "completion_tokens", "cache_read_tokens",
                     "cache_write_tokens", "total_tokens"):
            self.assertIsNone(observed[name], name)
        self.assertEqual((observed["response_ms"], observed["error_ms"]), (0, 0))
        self.assertFalse(observed["complete"])

    def test_missing_empty_garbage_and_oversized_inputs_never_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # a missing directory, and a path that is not a directory at all
            self.assertIsNone(reviewers.observe_session_usage(tmp / "nope"))
            plain = tmp / "plain.txt"
            plain.write_text("not a directory\n")
            self.assertIsNone(reviewers.observe_session_usage(plain))
            # an empty directory: no readable log exists
            (tmp / "empty").mkdir()
            self.assertIsNone(reviewers.observe_session_usage(tmp / "empty"))
            # garbage lines only (unparseable, non-object, no type): ignored,
            # and a log with no readable event is no readable log
            garbage = tmp / "garbage"
            garbage.mkdir()
            log = garbage / "session.jsonl"
            log.write_text("not json\n{]\n[1, 2]\nnull\n"
                           + json.dumps({"no": "type field"}) + "\n", encoding="utf-8")
            self.assertIsNone(reviewers.observe_session_usage(garbage))
            self.assertTrue(log.is_file())  # nothing was consumed or edited
            # an oversized file is refused; alone it means no readable log,
            # beside a normal log it is just skipped
            big = tmp / "oversized"
            big.mkdir()
            (big / "huge.jsonl").write_bytes(
                b"\n" * (reviewers.SESSION_LOG_LIMIT + 1))
            self.assertIsNone(reviewers.observe_session_usage(big))
            write_session_log(big, [session_start("2026-11-10T09:00:00Z"),
                                    session_request(1, "2026-11-10T09:00:01Z")])
            observed = reviewers.observe_session_usage(big)
            self.assertEqual(observed["files"], 1)  # only the readable log
            self.assertEqual(observed["requests"], 1)
            self.assertFalse(observed["complete"])  # 2 files exist on disk

    def test_a_pathologically_nested_line_never_raises(self):
        # json.loads raises RecursionError (a RuntimeError, NOT a ValueError)
        # on a deeply nested line: the helper honours its never-raises
        # contract standalone and reports no readable log instead. (The
        # exact depth is interpreter-dependent — CPython 3.14 parses 50000
        # nested arrays but raises at 200000.)
        nested = "[" * 200000 + "]" * 200000
        with tempfile.TemporaryDirectory() as tmp:
            log = write_session_log(tmp, [session_start("2026-11-10T09:00:00Z"),
                                          session_request(1, "2026-11-10T09:00:01Z")])
            with log.open("a", encoding="utf-8") as handle:
                handle.write(nested + "\n")
            observed = reviewers.observe_session_usage(tmp)
        self.assertIsNone(observed)

    def test_a_non_path_argument_returns_none_without_raising(self):
        # The helper is public: a caller passing something that is not a path
        # (None, a number) gets None, never a TypeError.
        for argument in (None, 123):
            with self.subTest(argument=argument):
                self.assertIsNone(reviewers.observe_session_usage(argument))


class OcrBudgetObservationTests(OcrWorld):
    """Stage 5 (`docs/plans/specs/s5-ocr-observed-usage.md`): every run
    record `run_ocr_review` returns carries two additive observations — the
    timing `budget` (status from the controller's monotonic elapsed time)
    and the `session_usage` read from the session dir after the subprocess
    ends, on every outcome. A fake subprocess and a pinned monotonic clock
    drive the three cases (no model call, no real waiting); the version-1
    result schema and the existing semantics stay unchanged."""

    #: The run record before Stage 5 — the two observations are ADDITIVE.
    PREVIOUS_RUN_KEYS = {"backend", "argv", "exit_code", "timed_out",
                         "elapsed_seconds", "output_file", "document",
                         "stdout_tail", "stderr_tail", "session_dir", "config"}

    def setUp(self):
        super().setUp()
        self.cfg.ocr_timeout_minutes = 10  # the live configuration: 600 s + 120 s

    def plant_session_log(self, prepared, lines):
        return write_session_log(prepared["scratch"]["session_dir"], lines)

    def run_with_fake_subprocess(self, prepared, *, elapsed_seconds, outcome):
        """`run_ocr_review` with a fake OCR subprocess and a pinned monotonic
        clock: the elapsed time and the outcome (normal exit or timeout) are
        exactly the case under test."""
        ticks = iter((1000.0, 1000.0 + elapsed_seconds))

        def fake_run(argv, **kwargs):
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
            output = argv[argv.index("--output") + 1]
            shutil.copyfile(FIXTURES / "result_complete.json", output)
            return subprocess.CompletedProcess(argv, 0, stdout="[ocr] done",
                                                stderr="")

        with mock.patch.object(reviewers, "time",
                               mock.Mock(monotonic=lambda: next(ticks))), \
                mock.patch.object(reviewers.subprocess, "run",
                                  side_effect=fake_run):
            return reviewers.run_ocr_review(prepared)

    def completed_session_log(self):
        """candidate-2's session shape: 9 requests, 8 responses, one retried
        provider error, a session_end — complete, reconciling exactly."""
        return [session_start("2026-11-10T09:00:00Z"),
                session_request(1, "2026-11-10T09:00:01Z"),
                session_response(1, "2026-11-10T09:01:00Z", 40000, 8000,
                                 28000, 1000, duration_ms=59000),
                session_request(2, "2026-11-10T09:01:01Z"),
                session_error(2, "2026-11-10T09:06:02Z"),
                session_request(3, "2026-11-10T09:06:03Z"),
                session_response(3, "2026-11-10T09:07:00Z", 42871, 9192,
                                 29024, 2000, duration_ms=57000),
                ignored_event("review_item_done"),
                session_end("2026-11-10T09:07:01Z")]

    def killed_session_log(self):
        """candidate-3's session shape: 11 finished responses plus the request
        in flight when the controller killed the run — a lower bound."""
        prompts = [10502] * 10 + [11058]
        completions = [3821] * 10 + [3826]
        cache_reads = [7366] * 10 + [7364]
        lines = [session_start("2026-11-10T10:00:00Z")]
        for no in range(1, 12):
            lines.append(session_request(no, f"2026-11-10T10:{no:02d}:00Z"))
            lines.append(session_response(no, f"2026-11-10T10:{no:02d}:30Z",
                                          prompts[no - 1], completions[no - 1],
                                          cache_reads[no - 1], 128, 25000))
        lines.append(session_request(12, "2026-11-10T11:01:00Z"))
        return lines

    def test_a_normal_exit_stays_within_budget_and_observes_the_session(self):
        prepared = self.prepare()
        self.plant_session_log(prepared, self.completed_session_log())
        run = self.run_with_fake_subprocess(prepared, elapsed_seconds=64.0,
                                            outcome="ok")
        self.assertEqual(run["budget"], {"ocr_timeout_seconds": 600,
                                         "deadline_seconds": 720.0,
                                         "grace_seconds": 120,
                                         "status": "within_budget"})
        # the session observation is exactly what the public helper reads
        self.assertEqual(run["session_usage"],
                         reviewers.observe_session_usage(
                             prepared["scratch"]["session_dir"]))
        self.assertTrue(run["session_usage"]["complete"])
        # additive: exactly the two new keys joined the run record
        self.assertEqual(set(run),
                         self.PREVIOUS_RUN_KEYS | {"budget", "session_usage"})
        # and the review outcome and version-1 schema are unchanged
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        self.assertTrue(result["complete"], result["failure"])
        self.assertEqual(set(result), RESULT_KEYS)

    def test_an_over_budget_run_within_the_deadline_is_labelled(self):
        # candidate-2: legal (the deadline wraps the budget with a grace) but
        # 11.7 s over OCR's own 10-minute budget — now labelled, not silent.
        prepared = self.prepare()
        self.plant_session_log(prepared, self.completed_session_log())
        run = self.run_with_fake_subprocess(prepared, elapsed_seconds=611.747,
                                            outcome="ok")
        self.assertFalse(run["timed_out"])
        self.assertEqual(run["budget"]["status"], "over_budget_within_deadline")
        self.assertEqual(run["budget"]["ocr_timeout_seconds"], 600)
        self.assertEqual(run["budget"]["deadline_seconds"], 720.0)
        usage = run["session_usage"]
        self.assertEqual((usage["requests"], usage["responses"],
                          usage["errors"], usage["unfinished_requests"]),
                         (3, 2, 1, 0))
        self.assertEqual(usage["error_ms"], 300002)
        self.assertTrue(usage["complete"])
        self.assertEqual(usage["prompt_tokens"], 82871)
        self.assertEqual(usage["total_tokens"], 100063)
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        self.assertTrue(result["complete"], result["failure"])
        self.assertEqual(set(result), RESULT_KEYS)

    def test_a_timed_out_run_carries_the_deadline_status_and_lower_bound(self):
        # candidate-3: the controller killed OCR at its deadline; the session
        # log still yields the observed lower bound while the version-1
        # result keeps its all-unknown usage and deadline failure.
        prepared = self.prepare()
        self.plant_session_log(prepared, self.killed_session_log())
        run = self.run_with_fake_subprocess(prepared, elapsed_seconds=720.009,
                                            outcome="timeout")
        self.assertTrue(run["timed_out"])
        self.assertEqual(run["budget"], {"ocr_timeout_seconds": 600,
                                         "deadline_seconds": 720.0,
                                         "grace_seconds": 120,
                                         "status": "deadline_exceeded"})
        usage = run["session_usage"]
        self.assertFalse(usage["complete"])
        self.assertEqual(usage["unfinished_requests"], 1)
        self.assertEqual(usage["prompt_tokens"], 116078)
        self.assertEqual(usage["completion_tokens"], 42036)
        self.assertEqual(usage["cache_read_tokens"], 81024)
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "deadline")
        self.assertEqual(result["usage"], dict.fromkeys(reviewers.USAGE_KEYS))
        self.assertEqual(set(result), RESULT_KEYS)

    def test_a_session_without_a_readable_log_reports_none(self):
        prepared = self.prepare()  # the session dir exists but holds no log
        run = self.run_with_fake_subprocess(prepared, elapsed_seconds=5.0,
                                            outcome="ok")
        self.assertIsNone(run["session_usage"])
        self.assertEqual(run["budget"]["status"], "within_budget")

    def test_an_observer_failure_never_changes_the_review_outcome(self):
        prepared = self.prepare()
        with mock.patch.object(reviewers, "observe_session_usage",
                               side_effect=RuntimeError("log read exploded")):
            run = self.run_with_fake_subprocess(prepared, elapsed_seconds=5.0,
                                                outcome="ok")
        self.assertIsNone(run["session_usage"])
        self.assertEqual(run["budget"]["status"], "within_budget")
        result = reviewers.normalize_ocr_result(run, self.expected(prepared))
        self.assertTrue(result["complete"], result["failure"])


class OcrPartialRetryTests(OcrWorld):
    """Stage 5 (`docs/plans/specs/s5-ocr-partial-retry.md`): `run_review`
    re-runs an OCR review EXACTLY ONCE when OCR itself reported partial
    coverage — the first attempt normalized to a held `run_failed` result
    whose document `status` is the string `"partial"`, exit 0, not timed
    out, and the attempt no longer than half of the configured OCR budget
    (so both attempts fit inside it). Every other outcome, and a partial
    one too slow to afford the retry, keeps today's single attempt; a
    retry whose fresh preparation is refused or blocked returns the FIRST
    attempt's held result. The earlier attempt's timing and session usage
    are recorded additively in the run record's `attempts` (never merged
    into the result's `usage`), and a review that never retries returns
    exactly today's records."""

    #: Today's run-record key set (the pre-Stage-5 keys plus the additive
    #: `budget`/`session_usage` observations): a review that never retries
    #: gains not one key beyond it.
    SINGLE_RUN_KEYS = OcrBudgetObservationTests.PREVIOUS_RUN_KEYS \
        | {"budget", "session_usage"}

    def partial_document(self, session_id="synthetic-partial-1"):
        """The observed incident's shape (the 2026-11-14 timing replay):
        OCR exited 0 but ended `status`/`terminal_state` `partial`, which
        normalizes to a held `run_failed` result."""
        document = live_document()
        document["status"] = "partial"
        document["manifest"]["terminal_state"] = "partial"
        document["session_id"] = session_id
        return document

    def complete_document(self):
        """A completing document whose `summary` reports its own tokens —
        the FINAL attempt's usage, distinct from the first attempt's
        planted session log."""
        document = json.loads((FIXTURES / "result_complete.json").read_text())
        document["summary"].update({"input_tokens": 999, "output_tokens": 99,
                                    "cache_read_tokens": 9, "total_tokens": 1098})
        return document

    def review_runs(self):
        """The fake binary's recorded review invocations (never previews);
        none yet before its first invocation."""
        seen = self.bin_dir / "seen.jsonl"
        if not seen.exists():
            return []
        return [entry for line in seen.read_text().splitlines() if line.strip()
                for entry in (json.loads(line),)
                if "review" in entry["argv"] and "--preview" not in entry["argv"]]

    def serve(self, documents, first_session_log=None):
        """Serve one result document per attempt (the last one repeats) — the
        controlled world's stand-in for two OCR runs answering differently —
        optionally planting a session log in the FIRST attempt's session
        dir. Returns the patcher over `run_ocr_review` and the list of
        prepared plans the attempts actually used."""
        real_run, calls = reviewers.run_ocr_review, []

        def wrapped(prepared):
            index = len(calls)
            calls.append(prepared)
            document = documents[min(index, len(documents) - 1)]
            self.write_result(document(prepared) if callable(document) else document)
            if index == 0 and first_session_log is not None:
                write_session_log(prepared["scratch"]["session_dir"],
                                  first_session_log)
            return real_run(prepared)

        return mock.patch.object(reviewers, "run_ocr_review",
                                 side_effect=wrapped), calls

    def test_a_partial_then_complete_attempt_is_retried_once_and_reviewed(self):
        # the earlier attempt's session log: distinctive tokens that must
        # land in `attempts` and NOWHERE in the result's usage
        log = [session_start("2026-11-10T09:00:00Z"),
               session_request(1, "2026-11-10T09:00:01Z"),
               session_response(1, "2026-11-10T09:00:10Z", 40000, 8000,
                                28000, 1000, duration_ms=9000),
               session_end("2026-11-10T09:00:11Z")]
        patcher, calls = self.serve([self.partial_document(), self.complete_document()],
                                    first_session_log=log)
        with patcher:
            record = self.run_backend_review()
        self.assertEqual(record["status"], "reviewed")
        self.assertTrue(record["result"]["complete"])
        # exactly two OCR runs, the retry a fresh preparation with its own
        # scratch root — and never a third
        self.assertEqual(len(self.review_runs()), 2)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0]["scratch"]["root"], calls[1]["scratch"]["root"])
        # the additive run-record keys: one earlier attempt, one retry
        run = record["run"]
        self.assertEqual(run["retry"], {"count": 1, "reason": "partial_coverage"})
        self.assertEqual(len(run["attempts"]), 1)
        [attempt] = run["attempts"]
        self.assertEqual(set(attempt), {"elapsed_seconds", "exit_code", "timed_out",
                                        "budget", "session_usage", "failure_kind",
                                        "scratch_root"})
        self.assertEqual(attempt["failure_kind"], "run_failed")
        self.assertEqual(attempt["exit_code"], 0)
        self.assertFalse(attempt["timed_out"])
        self.assertEqual(attempt["budget"]["status"], "within_budget")
        self.assertEqual(attempt["scratch_root"], calls[0]["scratch"]["root"])
        # the earlier attempt's session usage lives ONLY here...
        self.assertEqual(attempt["session_usage"]["prompt_tokens"], 40000)
        # ...never in the result's usage: that stays the FINAL attempt's
        self.assertEqual(record["result"]["usage"],
                         {"input_tokens": 999, "output_tokens": 99,
                          "cache_read_tokens": 9, "total_tokens": 1098,
                          "elapsed_ms": None})
        # and the result, status and artifacts come from the LAST attempt
        self.assertEqual(record["result"]["artifacts"]["raw_output"],
                         calls[1]["scratch"]["output_file"])
        self.assertEqual(run["output_file"], calls[1]["scratch"]["output_file"])

    def test_a_partial_attempt_exactly_half_the_budget_still_retries(self):
        # "at most half" is inclusive: a first attempt of exactly 450 s of
        # the 900 s budget still leaves room for the one retry
        patcher, calls = self.serve([self.partial_document(), self.complete_document()])
        half = self.cfg.ocr_timeout_minutes * 60 / 2
        ticks = iter((1000.0, 1000.0 + half,   # the first attempt: exactly half
                      2000.0, 2000.5))        # the retry: 0.5 s
        with patcher, mock.patch.object(reviewers, "time",
                                        mock.Mock(monotonic=lambda: next(ticks))):
            record = self.run_backend_review()
        self.assertEqual(record["status"], "reviewed")
        self.assertEqual(record["run"]["retry"]["count"], 1)
        self.assertEqual(record["run"]["attempts"][0]["elapsed_seconds"], half)
        self.assertEqual(len(self.review_runs()), 2)

    def test_a_partial_attempt_over_half_the_budget_is_not_retried(self):
        self.write_result(self.partial_document())
        half = self.cfg.ocr_timeout_minutes * 60 / 2
        ticks = iter((1000.0, 1000.0 + half + 0.001))  # one tick pair only
        with mock.patch.object(reviewers, "time",
                               mock.Mock(monotonic=lambda: next(ticks))):
            record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertEqual(record["result"]["failure"]["kind"], "run_failed")
        self.assertEqual(len(self.review_runs()), 1)  # exactly one OCR run
        run = record["run"]
        self.assertEqual(run["retry_skipped"], "no_time_for_retry")
        self.assertNotIn("attempts", run)
        self.assertNotIn("retry", run)
        self.assertEqual(json.loads(Path(record["artifacts"]["run_record"]).read_text()),
                         run)  # the stored record carries the skip reason too

    def test_two_partial_attempts_hold_with_the_second_failure(self):
        patcher, calls = self.serve([self.partial_document("synthetic-partial-1"),
                                     self.partial_document("synthetic-partial-2")])
        with patcher:
            record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertFalse(record["result"]["complete"])
        self.assertEqual(record["result"]["failure"]["kind"], "run_failed")
        # exactly two OCR runs — never a third — and the final result, run
        # record and artifacts are the SECOND attempt's
        self.assertEqual(len(self.review_runs()), 2)
        self.assertEqual(len(calls), 2)
        run = record["run"]
        self.assertEqual(run["retry"], {"count": 1, "reason": "partial_coverage"})
        self.assertEqual(len(run["attempts"]), 1)
        self.assertEqual(run["document"]["session_id"], "synthetic-partial-2")
        self.assertEqual(record["result"]["artifacts"]["raw_output"],
                         calls[1]["scratch"]["output_file"])
        self.assertNotIn("retry_skipped", run)

    def test_a_complete_first_attempt_returns_exactly_todays_record(self):
        record = self.run_backend_review()  # the default world: a complete result
        self.assertEqual(record["status"], "reviewed")
        self.assertEqual(set(record["result"]), RESULT_KEYS)
        run = record["run"]
        self.assertEqual(set(run), self.SINGLE_RUN_KEYS)  # not one new key
        for key in ("attempts", "retry", "retry_skipped"):
            self.assertNotIn(key, run)
        self.assertEqual(len(self.review_runs()), 1)
        # the stored run-record artifact is that same unchanged record
        self.assertEqual(json.loads(Path(record["artifacts"]["run_record"]).read_text()),
                         run)

    def test_every_other_outcome_keeps_todays_single_attempt(self):
        # requirement 2's never-retry list, each realized once: a non-zero
        # exit and a deadline kill through a controlled run record, the
        # rest through the fake binary serving the shaped document.
        findings = json.loads((FIXTURES / "result_with_findings.json").read_text())
        findings["comments"][0]["severity"] = "catastrophic"  # invalid_result

        def matched(mutate):
            """A per-attempt document: the recorded live fixture with its
            resolved range pointed at THAT attempt's prepared scratch
            commits (so the gates beyond the range decide), then mutated."""
            def build(prepared):
                document = live_document()
                source = document["manifest"]["input"]
                source["resolved_base"] = prepared["scratch"]["base"]
                source["resolved_head"] = prepared["scratch"]["head"]
                return mutate(document)
            return build

        def tool_failures(document):
            document["tool_calls"]["failure"] = 2
            return document

        def incomplete(document):
            document["manifest"]["coverage"]["completed"] = []
            return document

        cases = [
            ("non_zero_exit", "mock",
             self.run_record(document=self.partial_document(), exit_code=3), "ocr_error"),
            ("deadline_kill", "mock",
             self.run_record(document=self.partial_document(), exit_code=None,
                             timed_out=True), "deadline"),
            ("invalid_result", "serve", findings, "invalid_result"),
            ("range_mismatch", "serve", live_document(), "range_mismatch"),
            ("tool_failures", "serve_callable", matched(tool_failures), "tool_failures"),
            ("unknown_coverage", "serve",
             json.loads((FIXTURES / "result_unknown_coverage.json").read_text()),
             "unknown_coverage"),
            ("incomplete_coverage", "serve_callable", matched(incomplete),
             "incomplete_coverage"),
            ("budget_stop", "serve",
             json.loads((FIXTURES / "result_budget_partial.json").read_text()), "budget"),
        ]
        for name, how, payload, kind in cases:
            with self.subTest(outcome=name):
                already = len(self.review_runs())  # seen.jsonl spans subTests
                if how == "mock":
                    patcher = mock.patch.object(reviewers, "run_ocr_review",
                                                return_value=payload)
                elif how == "serve_callable":
                    patcher, _calls = self.serve([payload])
                else:
                    self.write_result(payload)
                    patcher = None
                if patcher is not None:
                    with patcher:
                        record = self.run_backend_review()
                        ran = reviewers.run_ocr_review.call_count
                else:
                    record = self.run_backend_review()
                    ran = None
                self.assertEqual(record["status"], "held")
                self.assertEqual(record["result"]["failure"]["kind"], kind)
                run = record["run"]
                for key in ("attempts", "retry", "retry_skipped"):
                    self.assertNotIn(key, run)
                if how == "mock":
                    self.assertEqual(ran, 1)  # the controlled record, used once
                    self.assertEqual(run, payload)  # and returned unchanged
                else:
                    self.assertEqual(set(run), self.SINGLE_RUN_KEYS)
                    self.assertEqual(len(self.review_runs()) - already, 1)

    def test_a_blocked_preparation_is_never_retried(self):
        preview = reviewable_preview(["app.py", "new_module.py"])
        preview["files"][1]["will_review"] = False
        preview["files"][1]["exclude_reason"] = "unsupported_ext"
        self.write_preview(preview)
        record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertEqual(record["result"]["failure"]["kind"], "blocked")
        self.assertIsNone(record["run"])
        self.assertEqual(self.review_runs(), [])  # no OCR run, no retry

    def test_a_retry_whose_result_is_refused_holds_from_the_last_attempt(self):
        # requirement 4's remainder: the retry RAN (two OCR runs, the
        # additive keys present), but its own result was refused — the
        # held invalid_result record is the LAST attempt's, still carrying
        # the earlier attempt additively
        refused = json.loads((FIXTURES / "result_with_findings.json").read_text())
        refused["comments"][0]["severity"] = "catastrophic"
        patcher, calls = self.serve([self.partial_document(), refused])
        with patcher:
            record = self.run_backend_review()
        self.assertEqual(record["status"], "held")
        self.assertEqual(record["result"]["failure"]["kind"], "invalid_result")
        self.assertEqual(len(self.review_runs()), 2)
        run = record["run"]
        self.assertEqual(run["retry"], {"count": 1, "reason": "partial_coverage"})
        self.assertEqual(len(run["attempts"]), 1)
        self.assertEqual(run["attempts"][0]["failure_kind"], "run_failed")
        self.assertEqual(run["output_file"], calls[1]["scratch"]["output_file"])
        self.assertEqual(json.loads(Path(record["artifacts"]["run_record"]).read_text()),
                         run)  # the stored record carries the additive keys too

    def test_a_failed_retry_preparation_returns_the_first_held_result(self):
        for mode in ("raise", "blocked"):
            with self.subTest(retry_preparation=mode):
                already = len(self.review_runs())  # seen.jsonl spans subTests
                real_prepare, calls = reviewers.prepare_ocr_review, []

                def flaky(package, cfg, scratch):
                    calls.append(None)
                    if len(calls) == 1:
                        return real_prepare(package, cfg, scratch)
                    if mode == "raise":
                        raise ValueError("the scratch disk vanished")
                    return {"backend": "ocr",
                            "blocked": ["changed file app.py is excluded from the "
                                        "OCR preview (unsupported_ext)"]}

                self.write_result(self.partial_document())
                with mock.patch.object(reviewers, "prepare_ocr_review",
                                       side_effect=flaky):
                    record = self.run_backend_review()
                self.assertEqual(record["status"], "held")
                # the FIRST attempt's held result stands, never a new blocked one
                self.assertEqual(record["result"]["failure"]["kind"], "run_failed")
                self.assertEqual(len(self.review_runs()) - already, 1)  # no retry OCR run
                run = record["run"]
                self.assertTrue(run["retry_skipped"]
                                .startswith("retry_preparation_failed:"), run["retry_skipped"])
                if mode == "raise":
                    self.assertIn("the scratch disk vanished", run["retry_skipped"])
                else:
                    self.assertIn("the OCR review is blocked", run["retry_skipped"])
                self.assertNotIn("attempts", run)
                self.assertNotIn("retry", run)


# -- the OCR background cap (s5-ocr-background-cap.md) --------------------
#
# OCR 1.13.6 aborts before any model call when the --background-file content
# exceeds 8000 CHARACTERS (not bytes). The old 65536-byte truncate-never-fail
# logic let an over-cap approved spec reach the run and fail as no_result (a
# reviewer-outage look); the builder now drops whole sections to fit and
# blocks only when the assignment plus the approved specification alone
# exceed the cap.

#: The byte-for-byte background of the default package: the within-cap pin —
#: a package under the cap renders exactly the original assembly.
WITHIN_CAP_BACKGROUND = """# Independent code review

## Assignment
- **Title**: Add VALUE
- **Task**: Add new_module with VALUE
- **Acceptance**: the module defines VALUE
- Stage check: `python3 -m unittest tests.test_app`

## Approved specification

# Approved spec
Add new_module.VALUE.

## Implementer's claim (unverified)
- summary: added new_module
- reported complete: True

## Controller-run check evidence

Treat edits that weaken these checks as findings.

### Call call0001
- applicability to the reviewed tree: current
- `python3 -m unittest tests.test_app` — exit 0, passed=True
"""


class OcrBackgroundCapTests(OcrWorld):
    """Stage 5 (`docs/plans/specs/s5-ocr-background-cap.md`): the review
    background stays within OCR's hard 8000-CHARACTER cap. A package within
    the cap renders byte-for-byte as before; an over-cap one drops whole
    sections — the controller-run check evidence first, then the
    implementer's claim — with one short final note (itself counted toward
    the cap) naming what was omitted and why; an assignment plus approved
    specification that alone exceed the cap block the preparation, naming
    both counts, with no OCR run."""

    def padded(self, extra):
        """The default package with `extra` characters appended to the
        approved specification's text (the spec appears verbatim exactly once
        in the background, so every padded character reaches the file once)."""
        spec = dict(self.package["approved_spec"])
        spec["text"] = spec["text"] + extra
        return {**self.package, "approved_spec": spec}

    def test_a_within_cap_package_renders_the_original_text_byte_for_byte(self):
        self.assertEqual(reviewers._background_markdown(self.package),
                         WITHIN_CAP_BACKGROUND)
        prepared = self.prepare()
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        self.assertEqual(Path(prepared["scratch"]["background_file"]).read_text(),
                         WITHIN_CAP_BACKGROUND)

    def test_exactly_the_cap_passes_unchanged(self):
        text = reviewers._background_markdown(self.package)
        self.assertEqual(len(text), 565)  # the pinned literal, as a length
        package = self.padded("x" * (reviewers.BACKGROUND_LIMIT - len(text)))
        expected = text.replace(self.package["approved_spec"]["text"],
                                package["approved_spec"]["text"], 1)
        self.assertEqual(len(expected), reviewers.BACKGROUND_LIMIT)
        prepared = self.prepare(package)
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        self.assertEqual(Path(prepared["scratch"]["background_file"]).read_text(),
                         expected)  # no drop, no note, byte-identical

    def test_one_character_over_the_cap_drops_the_evidence_with_a_note(self):
        text = reviewers._background_markdown(self.package)
        package = self.padded("x" * (reviewers.BACKGROUND_LIMIT + 1 - len(text)))
        prepared = self.prepare(package)
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        written = Path(prepared["scratch"]["background_file"]).read_text()
        self.assertLessEqual(len(written), reviewers.BACKGROUND_LIMIT)
        # the evidence section alone is dropped; everything else stays (the
        # command still appears once, in the Assignment's stage-check line)
        self.assertNotIn("## Controller-run check evidence", written)
        self.assertNotIn("### Call call0001", written)
        self.assertEqual(written.count("python3 -m unittest tests.test_app"), 1)
        self.assertIn("## Implementer's claim (unverified)", written)
        self.assertIn("Add new_module with VALUE", written)
        # one short final note names what was omitted and why — and the whole
        # file, note included, is within the cap
        self.assertEqual(written.count("omitted"), 1)
        self.assertIn("controller-run check evidence", written)

    def test_a_claim_that_still_overflows_is_dropped_after_the_evidence(self):
        report = dict(self.package["implementer_report"],
                      summary="s" * reviewers.BACKGROUND_LIMIT)
        package = {**self.padded(""), "implementer_report": report}
        prepared = self.prepare(package)
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        written = Path(prepared["scratch"]["background_file"]).read_text()
        self.assertLessEqual(len(written), reviewers.BACKGROUND_LIMIT)
        self.assertNotIn("## Controller-run check evidence", written)
        self.assertNotIn("## Implementer's claim (unverified)", written)
        self.assertIn("## Approved specification", written)
        # the one note names both dropped sections
        self.assertEqual(written.count("omitted"), 1)
        self.assertIn("controller-run check evidence", written)
        self.assertIn("implementer's claim", written)

    def test_non_ascii_text_counts_characters_not_bytes(self):
        # 4000 'é' characters are 8000 UTF-8 bytes: over the cap in bytes but
        # comfortably within it in characters, so nothing may be dropped.
        package = self.padded("é" * 4000)
        text = reviewers._background_markdown(self.package)
        expected = text.replace(self.package["approved_spec"]["text"],
                                package["approved_spec"]["text"], 1)
        self.assertGreater(len(expected.encode("utf-8")), reviewers.BACKGROUND_LIMIT)
        self.assertLessEqual(len(expected), reviewers.BACKGROUND_LIMIT)
        prepared = self.prepare(package)
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        self.assertEqual(Path(prepared["scratch"]["background_file"]).read_text(),
                         expected)

    def test_a_spec_alone_over_the_cap_blocks_with_counts_and_no_run(self):
        text = reviewers._background_markdown(self.package)
        core = text.split("\n\n## Implementer's claim")[0] + "\n"
        over = reviewers.BACKGROUND_LIMIT + 1 - len(core)  # core lands at 8001
        package = self.padded("x" * over)
        prepared = self.prepare(package)
        self.assertTrue(prepared["blocked"], prepared["blocked"])
        [reason] = [entry for entry in prepared["blocked"] if "condens" in entry]
        self.assertIn(str(reviewers.BACKGROUND_LIMIT + 1), reason)
        self.assertIn(str(reviewers.BACKGROUND_LIMIT), reason)
        # nothing is truncated: the background still carries every section
        written = Path(prepared["scratch"]["background_file"]).read_text()
        self.assertIn("## Controller-run check evidence", written)
        self.assertNotIn("omitted", written)
        # and the held result carries both counts with no OCR run at all
        record = reviewers.run_review(package, self.cfg, self.root / "scratch-run")
        self.assertEqual((record["backend"], record["status"]), ("ocr", "held"))
        self.assertEqual(record["result"]["failure"]["kind"], "blocked")
        self.assertIn(str(reviewers.BACKGROUND_LIMIT + 1),
                      record["result"]["failure"]["message"])
        self.assertIn("condens", record["result"]["failure"]["message"])
        self.assertIsNone(record["run"])
        self.assertFalse([entry for entry in self.seen()
                          if "review" in entry["argv"]
                          and "--preview" not in entry["argv"]])

    def test_a_core_that_fits_but_whose_note_cannot_is_returned_without_it(self):
        # the review's window finding: a core just under the cap with both a
        # claim and evidence present drops both sections and then cannot fit
        # the mandated drop note — the note is omitted (never a block, never
        # an over-cap file): the whole spec ships in at most 8000 characters
        text = reviewers._background_markdown(self.package)
        core = text.split("\n\n## Implementer's claim")[0] + "\n"
        package = self.padded("x" * (reviewers.BACKGROUND_LIMIT - len(core) - 5))
        prepared = self.prepare(package)
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        written = Path(prepared["scratch"]["background_file"]).read_text()
        self.assertLessEqual(len(written), reviewers.BACKGROUND_LIMIT)
        expected = core.replace(self.package["approved_spec"]["text"],
                                package["approved_spec"]["text"], 1)
        self.assertEqual(written, expected)  # the core only: no note fits
        self.assertNotIn("omitted", written)
        self.assertNotIn("## Controller-run check evidence", written)
        self.assertNotIn("## Implementer's claim (unverified)", written)

    def test_the_blocked_message_never_states_a_count_at_or_below_the_limit(self):
        # requirement 3 reserves blocking for a core that ITSELF exceeds the
        # cap: across the boundary window a blocker's stated count is always
        # over the limit, and every non-blocked text fits within it, whole
        # spec included
        text = reviewers._background_markdown(self.package)
        core = text.split("\n\n## Implementer's claim")[0] + "\n"
        for slack in range(-5, 120):
            with self.subTest(slack=slack):
                package = self.padded("x" * (reviewers.BACKGROUND_LIMIT
                                              - len(core) - slack))
                written, blocker = reviewers._background_text_and_blocker(package)
                if blocker is None:
                    self.assertLessEqual(len(written), reviewers.BACKGROUND_LIMIT)
                    self.assertIn(package["approved_spec"]["text"], written)
                else:
                    [count] = re.findall(r"alone are (\d+) characters", blocker)
                    self.assertGreater(int(count), reviewers.BACKGROUND_LIMIT)
                    self.assertIn("condens", blocker)

    def test_an_over_cap_evidence_package_changes_only_the_background(self):
        def normalized(prepared):
            text = json.dumps(prepared).replace(prepared["scratch"]["root"],
                                                "SCRATCH")
            # the synthetic scratch commits are time-stamped (commit-tree),
            # so they differ per prepare: normalize the ids themselves
            for synthetic in prepared["scratch"]["mapping"]:
                text = text.replace(synthetic, "SYNTH")
            return text

        plain = self.prepare()
        text = reviewers._background_markdown(self.package)
        padded = self.padded("x" * (reviewers.BACKGROUND_LIMIT + 1 - len(text)))
        over = self.prepare(padded)
        self.assertEqual(over["blocked"], [], over["blocked"])
        # the argv and every other prepared field are unchanged: only the
        # background FILE differs (the dropped evidence plus the note)
        self.assertEqual(normalized(over), normalized(plain))
        self.assertNotEqual(Path(over["scratch"]["background_file"]).read_text(),
                            Path(plain["scratch"]["background_file"]).read_text())


class OcrLiveShapeTests(unittest.TestCase):
    """Task 8d: `normalize_ocr_result` reads the live shape OCR v1.13.6
    actually emits — pinned by the recorded live fixture, the sanitized raw
    JSON of the approved 2026-11-09 canary. Completeness comes from the
    top-level `status` and `manifest.terminal_state`, the resolved range
    against the prepared scratch commits, `manifest.coverage` (completed ∪
    reused covers every changed file; failed empty; waived reported — a
    waived changed file is not complete) and `tool_calls.failure`; findings
    come from `comments[]`; usage from `summary` and `manifest.elapsed_ms`.
    No model call anywhere: the fixture IS the recorded output."""

    def run_record(self, document):
        return {"backend": "ocr", "argv": ["ocr", "review"], "exit_code": 0,
                "timed_out": False, "elapsed_seconds": 64.0,
                "output_file": "/scratch/result.json", "document": document,
                "stderr_tail": "", "session_dir": "/scratch/home/sessions"}

    def expected(self, document, **overrides):
        """The normalize context for a live-shaped document: the reviewed
        snapshots, the prepared scratch commits the manifest's resolved
        range must equal, and the changed files the coverage must cover."""
        source = document["manifest"]["input"]
        values = {"reviewed_base": source["requested_from"],
                  "reviewed_head": source["requested_head"],
                  "reviewed_tree": "t" * 40, "current_tree": "t" * 40,
                  "changed_files": ["canary_window.py"], "model": "glm-5.3",
                  "artifacts": {"raw_output": "/scratch/result.json"},
                  "scratch_base": source["resolved_base"],
                  "scratch_head": source["resolved_head"]}
        values.update(overrides)
        return values

    def normalize(self, document, **overrides):
        return reviewers.normalize_ocr_result(
            self.run_record(document), self.expected(document, **overrides))

    def test_the_recorded_live_fixture_normalizes_complete(self):
        document = live_document()
        result = self.normalize(document)
        self.assertTrue(result["complete"], result["failure"])
        self.assertIsNone(result["failure"])
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertFalse([key for key in result if "spec" in key])
        # Coverage from the manifest: the changed file completed, nothing
        # failed or waived.
        coverage = result["coverage"]
        self.assertTrue(coverage["complete"], coverage)
        self.assertEqual(coverage["source"], "manifest coverage")
        self.assertEqual(coverage["files"], {"canary_window.py": "completed"})
        self.assertEqual((coverage["failed"], coverage["waived"]), ([], []))
        # The planted off-by-one: one critical finding at line 26.
        [finding] = result["findings"]
        self.assertEqual((finding["severity"], finding["file"],
                          finding["line_start"], finding["line_end"],
                          finding["category"]),
                         ("critical", "canary_window.py", 26, 26, "bug"))
        self.assertEqual(finding["evidence"], document["comments"][0]["content"])
        self.assertEqual(finding["recommendation"],
                         document["comments"][0]["suggestion_code"])
        # The long `thinking` never lands in the normalized result: the raw
        # output stays the artifact of record.
        self.assertNotIn("thinking", finding)
        self.assertNotIn("Let me analyze", json.dumps(result))
        # Usage: the summary tokens and the manifest's elapsed time.
        self.assertEqual(result["usage"],
                         {"input_tokens": 24240, "output_tokens": 3477,
                          "cache_read_tokens": 19008, "total_tokens": 27717,
                          "elapsed_ms": 64051})
        # The critical finding blocks quality — never a spec verdict.
        self.assertEqual(result["quality_verdict"], "fail")

    def test_a_changed_file_missing_from_completed_holds(self):
        document = live_document()
        document["manifest"]["coverage"]["completed"] = []
        result = self.normalize(document)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "incomplete_coverage")
        self.assertIn("canary_window.py", result["failure"]["message"])
        self.assertEqual(result["coverage"]["files"],
                         {"canary_window.py": "not covered"})

    def test_a_failed_coverage_item_holds(self):
        document = live_document()
        coverage = document["manifest"]["coverage"]
        coverage["completed"] = []
        coverage["failed"] = [coverage["selected"][0]]
        result = self.normalize(document)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "incomplete_coverage")
        self.assertIn("canary_window.py", result["failure"]["message"])
        self.assertEqual(result["coverage"]["failed"], ["canary_window.py"])
        self.assertEqual(result["coverage"]["files"],
                         {"canary_window.py": "failed"})

    def test_a_waived_changed_file_holds_and_is_reported(self):
        document = live_document()
        coverage = document["manifest"]["coverage"]
        coverage["completed"] = []
        coverage["waived"] = [coverage["selected"][0]]
        result = self.normalize(document)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "incomplete_coverage")
        self.assertIn("canary_window.py", result["failure"]["message"])
        self.assertIn("waived", result["failure"]["message"])
        self.assertEqual(result["coverage"]["waived"], ["canary_window.py"])
        self.assertEqual(result["coverage"]["files"],
                         {"canary_window.py": "waived"})

    def test_a_non_complete_run_state_holds(self):
        for field, mutate in (("terminal_state",
                               lambda document: document["manifest"].__setitem__(
                                   "terminal_state", "degraded")),
                              ("status",
                               lambda document: document.__setitem__(
                                   "status", "partial"))):
            with self.subTest(field=field):
                document = live_document()
                mutate(document)
                result = self.normalize(document)
                self.assertFalse(result["complete"])
                self.assertEqual(result["failure"]["kind"], "run_failed")
                self.assertIn(field, result["failure"]["message"])

    def test_a_range_mismatch_holds(self):
        # The manifest names a different resolved head than the scratch
        # commit the controller prepared (the expected context stays the
        # pristine one — only the document's range is wrong).
        document = live_document()
        document["manifest"]["input"]["resolved_head"] = "f" * 40
        result = reviewers.normalize_ocr_result(
            self.run_record(document), self.expected(live_document()))
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "range_mismatch")

    def test_an_inverted_line_range_alone_does_not_hold(self):
        """Reviews d3e919b4b150, a543af93ace4, cdf205df8fa1: OCR's model asked
        file_read for start_line > end_line and continued; the run was complete."""
        document = live_document()
        document["tool_calls"]["failure"] = 1
        document["tool_calls"]["failure_by_tool"] = {"file_read": 1}
        document["tool_calls"]["failure_details"] = [
            {"tool_name": "file_read",
             "error": "invalid line range: start_line 1090 is greater than end_line 760"}]
        self.assertTrue(self.normalize(document)["complete"])
        # Any other failure beside it still holds, and so does an unexplained count.
        document["tool_calls"]["failure"] = 2
        document["tool_calls"]["failure_details"].append(
            {"tool_name": "file_read", "error": "ENOENT: canary_window.py"})
        self.assertEqual(self.normalize(document)["failure"]["kind"], "tool_failures")
        document["tool_calls"]["failure_details"].pop()
        self.assertEqual(self.normalize(document)["failure"]["kind"], "tool_failures")
        # A code_search whose regex git grep could not compile is the same kind of
        # argument error (review 3a3c355efa60); another git grep failure still holds.
        document["tool_calls"]["failure"] = 1
        document["tool_calls"]["failure_details"] = [
            {"tool_name": "code_search", "error": "git grep failed: exit status 128: "
             "fatal: -e option, ')': unmatched closing parenthesis"}]
        self.assertTrue(self.normalize(document)["complete"])
        document["tool_calls"]["failure_details"] = [
            {"tool_name": "code_search", "error": "git grep failed: exit status 128: "
             "fatal: not a git repository"}]
        self.assertEqual(self.normalize(document)["failure"]["kind"], "tool_failures")
        # An unrecognised details shape stays a conservative hold, never an exception.
        for shape in (7, {"tool_name": "file_read"}, "invalid line range: 9 > 1"):
            with self.subTest(details=shape):
                document["tool_calls"]["failure_details"] = shape
                self.assertEqual(self.normalize(document)["failure"]["kind"], "tool_failures")

    def test_a_non_string_tool_name_stays_a_conservative_hold(self):
        # Review f6257f67cae6: a failure_details entry whose tool_name or
        # tool is a list or dict (unhashable) must not raise — it simply is
        # not an argument error, so the run holds on tool_failures.
        document = live_document()
        document["tool_calls"]["failure"] = 1
        for bad in (["file_read"], {"tool": "file_read"}, 7):
            with self.subTest(name=bad):
                document["tool_calls"]["failure_details"] = [
                    {"tool_name": bad, "error": "invalid line range: 9 > 1"}]
                result = self.normalize(document)
                self.assertFalse(result["complete"])
                self.assertEqual(result["failure"]["kind"], "tool_failures")
        # The same entries under `tool` (the legacy spelling) hold too.
        document["tool_calls"]["failure_details"] = [
            {"tool": ["file_read"], "error": "invalid line range: 9 > 1"}]
        self.assertEqual(self.normalize(document)["failure"]["kind"], "tool_failures")

    def test_tool_failures_hold(self):
        document = live_document()
        document["tool_calls"]["failure"] = 2
        document["tool_calls"]["failure_by_tool"] = {"file_read": 2}
        document["tool_calls"]["failure_details"] = [
            {"tool": "file_read", "error": "ENOENT: canary_window.py"}]
        result = self.normalize(document)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "tool_failures")
        self.assertIn("2", result["failure"]["message"])
        self.assertIn("file_read", result["failure"]["message"])

    def test_a_missing_or_non_string_run_status_holds(self):
        # s5 cleanup 1 (8d review minor): a manifest-bearing document whose
        # top-level status is missing or not a string proves no completion —
        # run_failed, never a pass.
        for mutate in (lambda document: document.pop("status"),
                       lambda document: document.__setitem__("status", 123)):
            with self.subTest():
                document = live_document()
                mutate(document)
                result = self.normalize(document)
                self.assertFalse(result["complete"])
                self.assertEqual(result["failure"]["kind"], "run_failed")
                self.assertIn("status", result["failure"]["message"])

    def test_an_unverifiable_tool_failure_count_holds(self):
        # s5 cleanup 1 (8d review minor): without tool_calls — or without its
        # failure count — the tool-failure rule cannot be evaluated, and an
        # unevaluated rule is unknown_coverage, never an assumed zero.
        for mutate in (lambda document: document.pop("tool_calls"),
                       lambda document: document["tool_calls"].pop("failure")):
            with self.subTest():
                document = live_document()
                mutate(document)
                result = self.normalize(document)
                self.assertFalse(result["complete"])
                self.assertEqual(result["failure"]["kind"], "unknown_coverage")
                self.assertIn("tool", result["failure"]["message"])

    def test_a_manifest_range_the_context_cannot_verify_stays_unknown(self):
        # A manifest whose range cannot be checked against the prepared
        # scratch commits is a hold — unknown, never a pass.
        result = self.normalize(live_document(), scratch_base=None,
                                scratch_head=None)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failure"]["kind"], "unknown_coverage")


class ReviewResultAdapterTests(unittest.TestCase):
    """Task 8b: the one backend-dispatched adapter both review readers use.
    """

    @staticmethod
    def pi_report(**extra):
        report = {"summary": "reviewed", "complete": True, "status": "done",
                  "report_version": "2", "role": "task_review", "questions": [],
                  "checks": [{"command": "ls", "passed": True, "evidence": "ok"}],
                  "risks": "none", "spec_verdict": "pass", "quality_verdict": "pass",
                  "reviewed_base": "b" * 40, "reviewed_head": "h" * 40, "findings": []}
        report.update(extra)
        return report

    @staticmethod
    def ocr_result(**extra):
        result = {"backend": "ocr", "model": "glm-5.3", "reviewed_base": "b" * 40,
                  "reviewed_head": "h" * 40, "reviewed_tree": "t" * 40,
                  "complete": True,
                  "coverage": {"complete": True, "files": {}, "source": "summary counts",
                               "reason": None},
                  "findings": [],
                  "usage": {"input_tokens": None, "output_tokens": None,
                            "cache_read_tokens": None, "total_tokens": None,
                            "elapsed_ms": None},
                  "quality_verdict": "pass",
                  "artifacts": {"raw_output": "/scratch/result.json"}, "failure": None}
        result.update(extra)
        return result

    def test_legacy_pi_reports_validate_through_the_adapter(self):
        report = read_review_result(json.dumps(self.pi_report()), "task_review")
        self.assertEqual((report["spec_verdict"], report["report_version"]), ("pass", "2"))
        # a Pi report that breaks its schema is still refused
        with self.assertRaises(RoleReportError):
            read_review_result(json.dumps(self.pi_report(spec_verdict="maybe")), "task_review")

    def test_ocr_results_pass_through_their_own_schema(self):
        result = self.ocr_result()
        self.assertEqual(read_review_result(result, "task_review"), result)
        self.assertEqual(read_review_result(json.dumps(result), "final_review"), result)
        # the version-1 shape is enforced: a missing key is refused, and a
        # document is never repaired into a Pi report
        broken = {key: value for key, value in result.items() if key != "model"}
        with self.assertRaises(RoleReportError):
            read_review_result(broken, "task_review")
        with self.assertRaises(RoleReportError):
            read_review_result(self.ocr_result(complete="yes"), "task_review")

    def test_ocr_usage_must_map_the_fixed_fields_to_int_or_null(self):
        # s5 cleanup 1 (8d review minor): usage is exactly the fixed token
        # and time fields, each an integer or null — never a string, a bool
        # or a renamed/extra field.
        fixed = {"input_tokens": None, "output_tokens": None,
                 "cache_read_tokens": None, "total_tokens": None,
                 "elapsed_ms": None}
        for usage in ({key: value for key, value in fixed.items()
                       if key != "elapsed_ms"},          # a field missing
                      {**fixed, "tokens": None},           # an unknown field
                      {**fixed, "total_tokens": "27717"},  # a string
                      {**fixed, "total_tokens": True},     # a bool
                      "24240 tokens"):                     # not an object
            with self.subTest(usage=usage):
                with self.assertRaises(RoleReportError):
                    read_review_result(self.ocr_result(usage=usage), "task_review")
        counted = {"input_tokens": 24240, "output_tokens": 3477,
                   "cache_read_tokens": 19008, "total_tokens": 27717,
                   "elapsed_ms": None}
        self.assertEqual(read_review_result(self.ocr_result(usage=counted),
                                            "task_review")["usage"], counted)


#: The one source file the live canary's head commit changes (~30 lines,
#: one obvious planted defect: `window_average`'s loop bound drops the last
#: window — `range(len(values) - size)` should be `range(len(values) - size + 1)`).
CANARY_DEFECT_FILE = "canary_window.py"
CANARY_BASE_SOURCE = '''"""Small text and number helpers."""


def clip_lines(text, limit):
    """Return at most `limit` lines of `text`."""
    return "\\n".join(text.splitlines()[:limit])


def find_first_negative(numbers):
    """Return the index of the first negative number, or None."""
    for index, value in enumerate(numbers):
        if value < 0:
            return index
    return None
'''
CANARY_DEFECT_SOURCE = '''"""Small text and number helpers."""


def clip_lines(text, limit):
    """Return at most `limit` lines of `text`."""
    return "\\n".join(text.splitlines()[:limit])


def find_first_negative(numbers):
    """Return the index of the first negative number, or None."""
    for index, value in enumerate(numbers):
        if value < 0:
            return index
    return None


def window_average(values, size):
    """Return the average of every run of `size` consecutive values.

    For `size` >= 1 the result has exactly `len(values) - size + 1` entries;
    `window_average([1, 2, 3], 2)` is `[1.5, 2.5]`.
    """
    if size < 1:
        raise ValueError("size must be at least 1")
    averages = []
    for start in range(len(values) - size):
        window = values[start:start + size]
        averages.append(sum(window) / len(window))
    return averages
'''
#: The test file the canary's head commit ALSO edits (the Stage 5 fix: the
#: next approved live run must prove changed test files are reviewed —
#: OCR's default path exclusions dropped them with `default_path`). The
#: head's added test is exactly the one the planted defect fails.
CANARY_TEST_FILE = "tests/test_canary_window.py"
CANARY_TEST_BASE_SOURCE = '''"""Tests for the canary's text and number helpers."""
from canary_window import clip_lines, find_first_negative


def test_clip_lines_limits_the_line_count():
    assert clip_lines("a\\nb\\nc", 2) == "a\\nb"


def test_find_first_negative_indexes_or_none():
    assert find_first_negative([3, -1, 2]) == 1
    assert find_first_negative([1, 2]) is None
'''
CANARY_TEST_HEAD_SOURCE = '''"""Tests for the canary's text and number helpers."""
from canary_window import clip_lines, find_first_negative, window_average


def test_clip_lines_limits_the_line_count():
    assert clip_lines("a\\nb\\nc", 2) == "a\\nb"


def test_find_first_negative_indexes_or_none():
    assert find_first_negative([3, -1, 2]) == 1
    assert find_first_negative([1, 2]) is None


def test_window_average_covers_every_window():
    assert window_average([1, 2, 3], 2) == [1.5, 2.5]
    assert window_average([], 1) == []
'''
#: The short spec saying what the function must do (the package's approved
#: spec, exactly as `SuperpowersWorkflow.read_spec` reads it).
CANARY_SPEC = '''# Canary specification: text and number helpers

`clip_lines(text, limit)` returns at most `limit` lines of `text`.
`find_first_negative(numbers)` returns the index of the first negative
number, or `None` when there is none.

`window_average(values, size)` must return the average of EVERY window of
`size` consecutive values, oldest first: for `size >= 1` the result has
exactly `len(values) - size + 1` entries, so `window_average([1, 2, 3], 2)`
is `[1.5, 2.5]` and `window_average([], 1)` is `[]`. A `size` below 1 is
rejected with `ValueError`. The last window must never be dropped.
'''


class LiveOcrCanaryTests(unittest.TestCase):
    """Task 8c: the gated live OCR canary — WRITTEN, NOT RUN here.

    The plan's "separately authorized bounded live canary": one real `ocr`
    review (one model call) of a task-owned scratch repository whose head
    changes exactly one ~30-line Python file carrying one planted defect,
    through the real production path. It never runs in any suite: the manager
    runs it once on the outer host after the user approves the exact run, so
    it skips with an `OUTER-HOST-ONLY:` reason unless `AGENT_MANAGER_LIVE_OCR=1`
    is set there. Bounds: token budget 150000, timeout 10 minutes, two changed
    files (the defect file and the edited test file), credentials by reference. The api_key is read in-process, inside
    this gated body only, to grep for it — never printed. With
    `AGENT_MANAGER_LIVE_OCR_RECORD=1` also set, the sanitized raw OCR JSON is
    recorded to `tests/fixtures/ocr/live_<ocr version>.json` (the live shape
    gets pinned from that fixture; see QUALIFICATION.md).
    """

    TOKEN_BUDGET = 150000
    TIMEOUT_MINUTES = 10

    def setUp(self):
        if os.environ.get("AGENT_MANAGER_LIVE_OCR") != "1":
            self.skipTest(outer_host_reason(
                "the live OCR canary (one bounded real-`ocr` review, one LLM "
                "call) runs only on the outer host with AGENT_MANAGER_LIVE_OCR=1, "
                "after the user approves the exact run"))

    # -- the world, built with the production helpers --------------------

    def build_repository(self, root):
        """A task-owned scratch repository: a base commit, then a head commit
        changing the one small Python file with the planted defect AND
        editing a test file (so the run proves test paths are reviewed)."""
        repo = root / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "canary")
        git(repo, "config", "user.email", "canary@example.invalid")
        (repo / CANARY_DEFECT_FILE).write_text(CANARY_BASE_SOURCE)
        test = repo / CANARY_TEST_FILE
        test.parent.mkdir(parents=True)
        test.write_text(CANARY_TEST_BASE_SOURCE)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "canary base")
        base = git(repo, "rev-parse", "HEAD")
        (repo / CANARY_DEFECT_FILE).write_text(CANARY_DEFECT_SOURCE)
        test.write_text(CANARY_TEST_HEAD_SOURCE)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "canary head: window_average (planted defect) + test")
        return repo, base, git(repo, "rev-parse", "HEAD")

    def build_package(self, root, repo, base, head):
        """The evidence package in `WorkerCalls.review`'s exact shape, through
        the production helpers (`SuperpowersWorkflow.read_spec`, `Folder.diff`
        and `Folder.ignore_changes`, `write_review_package`) — never a
        hand-rolled different shape."""
        from agent_harness.workflow import SuperpowersWorkflow, write_review_package
        from agent_harness.worker import EXECUTION_EVIDENCE_NOTE
        folder = Folder(repo)
        spec_file = root / "spec.md"
        spec_file.write_text(CANARY_SPEC)
        package = {"folder": str(folder.path), "base": base, "head": head,
                   "approved_spec": SuperpowersWorkflow.read_spec(spec_file),
                   "task": {"title": "Add window_average",
                            "task": "Add window_average(values, size): the average of "
                                    "every window of size consecutive values, oldest first",
                            "acceptance": "window_average([1, 2, 3], 2) == [1.5, 2.5]; "
                                          "a size below 1 raises ValueError",
                            "checks": ["python3 -m unittest tests.test_canary_window"]},
                   "implementer_report": {"summary": "added window_average over "
                                                     "consecutive windows",
                                          "complete": True},
                   "implementer_call": "canary",
                   "execution_evidence": [],
                   "execution_evidence_note": EXECUTION_EVIDENCE_NOTE,
                   "ignore_changes": folder.ignore_changes(base, head),
                   "diff": folder.diff(base, head)}
        file = write_review_package(root / "review-packages", "canary-live", package)
        return package, file

    def expected_context(self, folder, base, head, model, run, prepared):
        """The normalize context, the same fields `reviewers.run_review`
        passes: the reviewed snapshots, the unchanged current tree, the
        changed files, the model, the pinned artifacts, and the prepared
        scratch commits the manifest's resolved range must equal (Task 8d)."""
        return {"reviewed_base": base, "reviewed_head": head,
                "reviewed_tree": folder.tree(head), "current_tree": folder.tree(head),
                "changed_files": [CANARY_DEFECT_FILE, CANARY_TEST_FILE],
                "model": model,
                "artifacts": {"raw_output": run["output_file"],
                              "background_file": prepared["scratch"]["background_file"]},
                "scratch_base": prepared["scratch"]["base"],
                "scratch_head": prepared["scratch"]["head"]}

    # -- the credential grep (in-process only, never printed) -------------

    @staticmethod
    def credential_markers():
        """The user's real OCR api keys, read in-process ONLY to grep for
        them below; never printed, never written, never in a message."""
        source = reviewers.ocr_config_source()
        if not source.is_file():
            return []
        try:
            document = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        markers = []

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "api_key" and isinstance(value, str) and value.strip():
                        markers.append(value)
                    else:
                        walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(document)
        return markers

    # -- the repository byte-identity proof -------------------------------

    @staticmethod
    def digest(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None

    def repository_state(self, repo):
        """Every ref, HEAD and the index, byte-identical."""
        state = {"HEAD": self.digest(repo / ".git" / "HEAD"),
                 "refs": {str(path.relative_to(repo / ".git")): self.digest(path)
                          for path in sorted((repo / ".git" / "refs").rglob("*"))
                          if path.is_file()},
                 "index": self.digest(repo / ".git" / "index")}
        packed = repo / ".git" / "packed-refs"
        if packed.exists():
            state["packed-refs"] = self.digest(packed)
        return state

    # -- the recorded fixture ---------------------------------------------

    @staticmethod
    def fixture_name(version):
        """`live_<ocr version>.json`, sanitized into a safe filename."""
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", version).strip("_")
        return f"live_{safe}.json"

    @staticmethod
    def sanitized_raw(run, root):
        """The raw OCR JSON sanitized for the fixture: no key, no absolute
        home paths and no host-specific scratch paths."""
        document = run.get("document") if isinstance(run.get("document"), dict) else {}
        text = json.dumps(document, indent=2, ensure_ascii=False)
        for needle, label in ((str(Path.home()), "<home>"), (str(root), "<scratch>")):
            text = text.replace(needle, label)
        return text + "\n"

    @staticmethod
    def token_usage(document):
        """The token count when the result reports one: (field, value).
        The live v1.13.6 shape reports it as ``summary.total_tokens``."""
        for name in ("total_tokens", "tokens_used", "tokens"):
            value = document.get(name)
            if isinstance(value, int) and not isinstance(value, bool):
                return name, value
        usage = document.get("usage")
        if isinstance(usage, dict):
            for name in ("total_tokens", "tokens"):
                value = usage.get(name)
                if isinstance(value, int) and not isinstance(value, bool):
                    return f"usage.{name}", value
        summary = document.get("summary")
        if isinstance(summary, dict):
            value = summary.get("total_tokens")
            if isinstance(value, int) and not isinstance(value, bool):
                return "summary.total_tokens", value
        return None, None

    # -- the canary --------------------------------------------------------

    def test_one_bounded_live_review(self):
        root = Path(tempfile.mkdtemp(prefix="agent-manager-ocr-canary-")).resolve()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        cfg = Config()  # the user's OCR configuration: provider/model/effort
        cfg.ocr_token_budget = self.TOKEN_BUDGET
        cfg.ocr_timeout_minutes = self.TIMEOUT_MINUTES
        repo, base, head = self.build_repository(root)
        package, _file = self.build_package(root, repo, base, head)
        folder = Folder(repo)
        before = self.repository_state(repo)

        prepared = reviewers.prepare_ocr_review(package, cfg, root / "scratch")
        self.assertEqual(prepared["blocked"], [], prepared["blocked"])
        self.assertEqual(prepared["package"]["changed_files"],
                         [CANARY_DEFECT_FILE, CANARY_TEST_FILE])
        self.assertEqual((prepared["identity"]["provider"], prepared["identity"]["model"],
                          prepared["identity"]["effort"]),
                         (cfg.ocr_provider, cfg.ocr_model, cfg.ocr_effort))
        self.assertEqual(prepared["run"]["token_budget"], self.TOKEN_BUDGET)
        self.assertEqual(prepared["run"]["timeout_minutes"], self.TIMEOUT_MINUTES)
        run = reviewers.run_ocr_review(prepared)
        result = reviewers.normalize_ocr_result(
            run, self.expected_context(folder, base, head, cfg.ocr_model, run, prepared))

        # Record the sanitized live shape FIRST: a failing check below must
        # not lose the one approved live run's output (the 2026-11-09 run did).
        markers = self.credential_markers()
        if os.environ.get("AGENT_MANAGER_LIVE_OCR_RECORD") == "1":
            sanitized = self.sanitized_raw(run, root)
            for marker in markers:
                self.assertFalse(marker in sanitized, "the recorded fixture would "
                                                      "carry the api key")
            self.assertNotIn(str(Path.home()), sanitized)
            fixture = FIXTURES / self.fixture_name(prepared["identity"]["version"])
            fixture.write_text(sanitized, encoding="utf-8")

        # the bounded live review completed, covered the changed file and
        # found the planted defect's file (line range when OCR gives one).
        self.assertTrue(result["complete"], result["failure"])
        self.assertIsNone(result["failure"])
        self.assertTrue(result["coverage"]["complete"], result["coverage"])
        if result["coverage"]["files"]:
            # the changed TEST file is reviewed too — the Stage 5 fix's proof
            self.assertIn(CANARY_TEST_FILE, result["coverage"]["files"])
            self.assertIn(CANARY_DEFECT_FILE, result["coverage"]["files"])
        lines_in_file = len(CANARY_DEFECT_SOURCE.splitlines())
        hits = [finding for finding in result["findings"]
                if finding["file"] == CANARY_DEFECT_FILE]
        self.assertTrue(hits, "no finding points at the planted defect's file; "
                              f"files named: {sorted({f['file'] for f in result['findings']})}")
        for finding in hits:
            if finding["line_start"] is not None:
                end = finding["line_end"] or finding["line_start"]
                self.assertGreaterEqual(finding["line_start"], 1)
                self.assertLessEqual(end, lines_in_file)
        for finding in result["findings"]:
            self.assertIn(finding["severity"], ("critical", "important", "minor"))
        # no specification verdict is ever synthesized from OCR findings
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertFalse([key for key in result if "spec" in key])
        # the user's repository refs/HEAD/index are untouched by the review
        self.assertEqual(self.repository_state(repo), before)

        # the api_key appears in no artifact, record or log the run wrote.
        # The key is read in-process ONLY here, to grep for it; the assertion
        # messages never carry it.
        markers = self.credential_markers()
        self.assertTrue(markers, "no api_key found in the user's OCR configuration; "
                                 "the canary needs the real credentials")
        records = [json.dumps(prepared), json.dumps(run), json.dumps(result)]
        home = Path(prepared["scratch"]["home"]).resolve()
        artifacts = [path for path in sorted(Path(prepared["scratch"]["root"]).rglob("*"))
                     if path.is_file() and home not in path.resolve().parents]
        texts = records + [path.read_text(encoding="utf-8", errors="replace")
                           for path in artifacts]
        for marker in markers:
            self.assertFalse(any(marker in text for text in texts),
                             "the OCR api key leaked into an artifact, record or log "
                             "the run wrote")

        document = run.get("document") if isinstance(run.get("document"), dict) else {}
        field, tokens = self.token_usage(document)
        print(f"[live-ocr-canary] exit={run['exit_code']} complete={result['complete']} "
              f"coverage={result['coverage']['source']}:{result['coverage']['complete']} "
              f"findings={len(result['findings'])} blocking="
              f"{sum(1 for f in result['findings'] if f['severity'] in ('critical', 'important'))} "
              f"tokens={field + '=' + str(tokens) if field else 'unreported'}")


if __name__ == "__main__":
    unittest.main()
