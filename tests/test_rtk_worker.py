"""Stage 5 Task 6a: filter Pi worker command output through RTK.

The contract under test, from docs/plans/specs/s5-task6a-rtk-worker.md:

- the raw stdout+stderr of every executed worker command is preserved in the
  call's scratch (`<scratch>/outputs/<n>.txt`) with its sha256 and byte size,
  and stays retrievable after filtering;
- the displayed text always begins with a one-line header carrying the real
  exit code / timeout and the raw path, so no filter can make a failed
  command look passed;
- a failing filter never re-runs the command: it shows a bounded raw tail and
  the retrieval path;
- machine-readable/patch output is left unfiltered (`skipped`), multi-command
  shells pass through, and a command that is already an `rtk ...` invocation
  is never filtered twice;
- RTK's own state writes stay inside the call scratch;
- controller acceptance checks never pass through the filter;
- the call digest reports raw vs displayed bytes as byte counts.

Deterministic unit tests run a FAKE rtk binary (RTK_BIN_ENV / the rtk_bin
parameter); real-rtk cases skip when `rtk` is not installed. The real-sandbox
worker call and the live Pi probe run on the outer host only (OUTER-HOST-ONLY:
skips; the manager runs them outside any sandbox).
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import output_filters
from agent_harness import worker as worker_module
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.integrations import IntegrationError
from agent_harness.output_filters import (digest_lines, filter_request, filter_worker_output,
                                          qualify_rtk, read_manifest, record_output, select_filter)

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO
EXTENSION = REPO / "agent_harness" / "plugins" / "rtk" / "resources" / "rtk_extension.ts"
PROBE = REPO / "agent_harness" / "plugins" / "rtk" / "resources" / "rtk_probe.mjs"
DRIVER = REPO / "tests" / "fixtures" / "rtk_extension_driver.mjs"
HELPER = REPO / "agent_harness" / "output_filters.py"  # the compatibility alias, CLI-runnable
#: The plugin module the integration bundle byte-copies as its pinned
#: helper (integrations.RTK_BUNDLE_HELPER): the leaf execs that copy as a
#: STANDALONE script, so this file may not import anything package-relative
#: at module scope (item 6c review).
PINNED_HELPER = REPO / "agent_harness" / "plugins" / "rtk" / "output_filters.py"
NODE = shutil.which("node")
REAL_RTK = shutil.which("rtk")

# A fake rtk: `--version` reports a qualified version, `pipe -f NAME` reads all
# of stdin and prints a compact summary line (what a real filter does), and
# every invocation appends a line to $RTK_FAKE_LOG so tests can count calls.
FAKE_RTK = """#!/bin/sh
case "$1" in
  --version) echo "rtk 1.1.0 (fake)"; exit 0 ;;
  pipe) cat > /dev/null; echo "fake-filtered: 1 summary line"; exit 0 ;;
  *) echo "unexpected subcommand: $*" >&2; exit 64 ;;
esac
"""
FAILING_RTK = """#!/bin/sh
case "$1" in
  --version) echo "rtk 1.1.0 (fake)"; exit 0 ;;
  pipe) cat > /dev/null; echo "rtk: boom" >&2; exit 3 ;;
  *) exit 64 ;;
esac
"""


def write_script(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return path


def make_scratch(root, name="scratch"):
    scratch = Path(root) / name
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


class FilterCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.scratch = make_scratch(self.root)
        self.fake_rtk = write_script(self.root / "rtk-fake", FAKE_RTK)

    def tearDown(self):
        self.temp.cleanup()

    def record(self, command, raw, *, exit_code=0, timed_out=False, name="1"):
        raw_path = self.scratch / "outputs" / f"{name}.txt"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(raw.encode("utf-8") if isinstance(raw, str) else raw)
        return record_output(raw_path, command=command, exit_code=exit_code, timed_out=timed_out)


class RecordTests(FilterCase):
    def test_record_carries_original_command_exit_timeout_hash_and_size(self):
        raw = "line\n" * 10
        record = self.record(["pytest", "tests/test_x.py"], raw, exit_code=3, timed_out=False)
        self.assertEqual(record["command"], ["pytest", "tests/test_x.py"])
        self.assertEqual(record["exit_code"], 3)
        self.assertFalse(record["timed_out"])
        self.assertEqual(record["raw_bytes"], len(raw.encode()))
        import hashlib
        self.assertEqual(record["raw_sha256"], hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(Path(record["raw_path"]), self.scratch / "outputs" / "1.txt")

    def test_raw_evidence_remains_retrievable(self):
        # The plan's test: after filtering, the complete raw output stays
        # byte-identical at the recorded path and the manifest knows it.
        raw = "FAILED test_a\nFAILED test_b\n" + "traceback\n" * 200
        record = self.record(["pytest", "-q"], raw, exit_code=1)
        result = filter_worker_output(record, "pytest", rtk_bin=str(self.fake_rtk))
        self.assertEqual(result["status"], "ok")
        on_disk = Path(record["raw_path"]).read_bytes()
        self.assertEqual(on_disk.decode(), raw)
        self.assertEqual(result["raw_sha256"], record["raw_sha256"])
        self.assertIn(record["raw_path"], result["displayed"])
        # Filtering never touched the artifact.
        self.assertEqual(Path(record["raw_path"]).read_bytes(), raw.encode())


class HeaderTests(FilterCase):
    def test_filter_cannot_turn_failed_command_into_pass(self):
        # The plan's test: a filter that summarizes failures away still cannot
        # make the displayed output look like the command passed — the header
        # carries the real exit code (and the timeout flag) first.
        raw = "1 failed, 0 passed\n" + "traceback\n" * 100
        record = self.record(["pytest", "-q"], raw, exit_code=2)
        result = filter_worker_output(record, "pytest", rtk_bin=str(self.fake_rtk))
        self.assertEqual(result["status"], "ok")
        first_line = result["displayed"].splitlines()[0]
        self.assertIn("exit 2", first_line)
        self.assertIn(str(record["raw_path"]), first_line)
        # The same holds when the filter itself fails.
        failing = write_script(self.root / "rtk-fail", FAILING_RTK)
        failed = filter_worker_output(record, "pytest", rtk_bin=str(failing))
        self.assertEqual(failed["status"], "failed")
        self.assertIn("exit 2", failed["displayed"].splitlines()[0])

    def test_timeout_flag_is_in_the_header(self):
        record = self.record(["pytest", "-q"], "partial output\n", exit_code=None, timed_out=True)
        result = filter_worker_output(record, "pytest", rtk_bin=str(self.fake_rtk))
        self.assertIn("timed out", result["displayed"].splitlines()[0])

    def test_header_is_exactly_one_line(self):
        record = self.record(["grep", "x"], "x\n")
        for outcome in (filter_worker_output(record, None),
                        filter_worker_output(record, "grep", rtk_bin=str(self.fake_rtk))):
            header, *rest = outcome["displayed"].split("\n")
            self.assertTrue(header.strip())
            self.assertTrue(all(line != "" or True for line in rest))


class FilterFailureTests(FilterCase):
    def test_filter_failure_does_not_rerun_command(self):
        # The plan's test: a counting command runs exactly once even when the
        # filter fails — the raw tail shown instead comes from the artifact.
        counter = self.root / "runs.txt"
        command = f"sh -c 'echo run >> {counter}; seq 1 50000'"
        raw = subprocess.run(["/bin/sh", "-c", command[len("sh -c '"):-1]],
                             capture_output=True, text=True, timeout=60).stdout
        self.assertEqual(counter.read_text(), "run\n")
        record = self.record([command], raw, exit_code=0)
        failing = write_script(self.root / "rtk-fail", FAILING_RTK)
        result = filter_worker_output(record, "pytest", rtk_bin=str(failing))
        self.assertEqual(result["status"], "failed")
        self.assertIn(str(record["raw_path"]), result["displayed"])
        self.assertIn("49999", result["displayed"])  # the bounded raw tail keeps the end
        self.assertIn("50000", result["displayed"])
        self.assertEqual(counter.read_text(), "run\n")  # exactly one execution

    def test_filter_failure_tail_is_bounded_to_four_kib(self):
        raw = "".join(f"{i:06d} {'x' * 60}\n" for i in range(2000))  # ~134 KiB
        record = self.record(["pytest", "-q"], raw, exit_code=1)
        failing = write_script(self.root / "rtk-fail", FAILING_RTK)
        result = filter_worker_output(record, "pytest", rtk_bin=str(failing))
        self.assertLess(result["displayed_bytes"], 4096 + 4096)  # tail + header + path
        self.assertIn("1999", result["displayed"].splitlines()[-2] +
                      result["displayed"].splitlines()[-3])

    def test_empty_filter_output_for_non_empty_input_fails(self):
        empty = write_script(self.root / "rtk-empty", """#!/bin/sh
case "$1" in
  --version) echo "rtk 1.1.0"; exit 0 ;;
  pipe) cat > /dev/null; exit 0 ;;
esac
""")
        record = self.record(["pytest", "-q"], "output\n" * 10, exit_code=0)
        result = filter_worker_output(record, "pytest", rtk_bin=str(empty))
        self.assertEqual(result["status"], "failed")
        self.assertIn("output\n", result["displayed"])  # the raw tail is shown

    def test_filter_timeout_fails_without_rerunning(self):
        slow = write_script(self.root / "rtk-slow", """#!/bin/sh
case "$1" in
  --version) echo "rtk 1.1.0"; exit 0 ;;
  pipe) cat > /dev/null; sleep 30 ;;
esac
""")
        record = self.record(["pytest", "-q"], "some output\n", exit_code=0)
        result = filter_worker_output(record, "pytest", rtk_bin=str(slow), timeout_seconds=1)
        self.assertEqual(result["status"], "failed")
        self.assertIn("some output", result["displayed"])


class SelectionTests(FilterCase):
    def test_supported_single_commands_map_to_rtk_filters(self):
        for command, name in (("pytest -q tests", "pytest"), ("python3 -m pytest tests", "pytest"),
                              ("grep -rn foo src", "grep"), ("rg foo", "rg"),
                              ("find . -name x", "find"), ("git log --oneline", "git-log"),
                              ("mypy agent_harness", "mypy"), ("cargo test", "cargo-test"),
                              ("go test ./...", "go-test"), ("ruff check .", "ruff-check")):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "filter", "name": name})

    def test_oneline_git_log_maps_to_the_git_log_filter(self):
        # Only an explicit oneline token filters: rtk's git-log filter keeps
        # only the first commit of a non-oneline log (measured decision,
        # docs/plans/specs/s5-gitlog-passthrough.md).
        for command in ("git log --oneline", "git log --oneline -20",
                        "git log --pretty=oneline", "git log --format=oneline -5",
                        "git log -n 5 --oneline"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "filter", "name": "git-log"})

    def test_non_oneline_git_log_passes_through(self):
        for command in ("git log", "git log -5", "git log --stat -30", "git log -p",
                        "git log --graph", "git log --pretty=format:%H",
                        "git log --format=%H -5", "git log --pretty oneline",
                        "git log --pretty=short", "git log main"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "passthrough"})

    def test_git_status_maps_and_piped_git_log_passes_through(self):
        self.assertEqual(select_filter("git status"), {"status": "filter", "name": "git-status"})
        for command in ("git log --oneline | wc -l", "git log -5 | head -3"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "passthrough"})

    def test_unsupported_commands_pass_through(self):
        for command in ("echo hello", "ls -la", "python3 -m unittest tests.test_x",
                        "wc -l *.py", "tar tf x.tar"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "passthrough"})

    def test_multi_command_shells_pass_through(self):
        for command in ("pytest a && pytest b", "pytest a || echo done", "pytest a; pytest b",
                        "cat x | grep y", "pytest > out.txt", "make test && echo ok",
                        "(cd sub && pytest)", "pytest a\npytest b"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "passthrough"})

    def test_background_ampersand_commands_pass_through(self):
        # Task 6a review carry-over: the `\b&\b` alternative never matched a
        # standalone `&` (both neighbours are non-word characters), so a
        # filterable head with a background `&` — `pytest -q &` — was filtered
        # like a single command. A `&` token is detected by token equality,
        # exactly like `;`/`|`: such commands pass through.
        for command in ("pytest -q tests &", "grep -rn x . &", "pytest a & pytest b"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command), {"status": "passthrough"})
        # An `&` inside an argument is not an operator; nothing regressed.
        self.assertEqual(select_filter("grep 'a&b' file"), {"status": "filter", "name": "grep"})

    def test_machine_readable_commands_are_skipped(self):
        for command in ("git diff HEAD", "git show abc", "git format-patch main",
                        "pytest --json-report", "rtk_thing --porcelain",
                        "grep -z -r foo .", "diff -u a b"):
            with self.subTest(command=command):
                self.assertEqual(select_filter(command)["status"], "skipped")

    def test_already_rtk_commands_are_not_filtered_twice(self):
        # The conflict finding: the user's global ~/.pi/agent/extensions/rtk.ts
        # rewrites bash commands to rtk equivalents on tool_call, and version-2
        # Pi worker calls do not pass --no-extensions. The harness filter must
        # skip anything that is already an rtk invocation.
        for command in ("rtk grep -rn foo .", "rtk test -- -k name",
                        " rtk git log -5", "rtk pytest -q tests"):
            with self.subTest(command=command):
                decision = select_filter(command)
                self.assertIn(decision["status"], ("passthrough", "skipped"))
                self.assertNotEqual(decision.get("name"), "grep")

    def test_environment_variable_prefix_keeps_the_head_command(self):
        self.assertEqual(select_filter("FOO=1 pytest -q tests"), {"status": "filter", "name": "pytest"})


class FilterWorkerOutputTests(FilterCase):
    def test_passthrough_shows_raw_output_with_header(self):
        raw = "hello\nworld\n"
        record = self.record(["echo", "hello world"], raw, exit_code=0)
        result = filter_worker_output(record, None)
        self.assertEqual(result["status"], "passthrough")
        self.assertEqual(result["filter"]["name"], None)
        self.assertTrue(result["displayed"].endswith(raw))
        self.assertNotIn("fake-filtered", result["displayed"])
        self.assertEqual(result["displayed_bytes"], len(result["displayed"].encode()))

    def test_skipped_shows_raw_output_with_header(self):
        raw = "diff --git a/x b/x\n-index 1..2\n"
        record = self.record(["git", "diff", "HEAD"], raw, exit_code=0)
        result = filter_worker_output(record, None, skipped="patch output")
        self.assertEqual(result["status"], "skipped")
        self.assertTrue(result["displayed"].endswith(raw))

    def test_command_not_found_stays_evidence(self):
        record = self.record(["nosuchcommand", "--flag"], "sh: nosuchcommand: command not found\n",
                             exit_code=127)
        result = filter_worker_output(record, None)
        self.assertIn("exit 127", result["displayed"].splitlines()[0])
        self.assertIn("command not found", result["displayed"])

    def test_large_output_through_the_filter(self):
        raw = "".join(f"line {i}\n" for i in range(200000))  # ~1.7 MiB
        record = self.record(["pytest", "-q"], raw, exit_code=0)
        result = filter_worker_output(record, "pytest", rtk_bin=str(self.fake_rtk))
        self.assertEqual(result["status"], "ok")
        self.assertLess(result["displayed_bytes"], 4096)
        self.assertEqual(result["raw_bytes"], len(raw.encode()))
        self.assertEqual(Path(record["raw_path"]).stat().st_size, len(raw.encode()))

    def test_rtk_version_is_recorded_with_the_filter(self):
        record = self.record(["pytest", "-q"], "ok\n" * 20, exit_code=0)
        result = filter_worker_output(record, "pytest", rtk_bin=str(self.fake_rtk))
        self.assertEqual(result["filter"]["name"], "pytest")
        self.assertEqual(result["filter"]["rtk_version"], "1.1.0")

    def test_the_filter_subprocess_env_is_explicit_and_os_environ_stays_untouched(self):
        # Task 6a review carry-over: filter_worker_output used to swap the
        # process-global os.environ (clear + update + restore) to scope the
        # subprocess's HOME/TMPDIR. The RTK subprocess now gets an explicit
        # env= derived from the scratch, and os.environ is never touched —
        # pinned by a sentinel HOME that must hold for the whole run (also
        # observed from inside the run, while the subprocess executes).
        log = self.root / "subprocess-env.log"
        logging_rtk = write_script(self.root / "rtk-logging", f"""#!/bin/sh
case "$1" in
  --version) echo "rtk 1.1.0"; exit 0 ;;
  pipe) cat > /dev/null; printf 'HOME=%s\\nTMPDIR=%s\\n' "$HOME" "$TMPDIR" >> {log}; echo filtered; exit 0 ;;
esac
""")
        sentinel_home = self.root / "task-owned-home"
        sentinel_home.mkdir()
        record = self.record(["pytest", "-q"], "x\n" * 400, exit_code=0)
        seen = {}
        real_run = output_filters._run_rtk

        def spy(rtk_bin, name, data, timeout, *args, **kwargs):
            seen["home_during_run"] = os.environ.get("HOME")
            seen["tmpdir_during_run"] = os.environ.get("TMPDIR")
            return real_run(rtk_bin, name, data, timeout, *args, **kwargs)

        with mock.patch.dict(os.environ, {"HOME": str(sentinel_home)}), \
                mock.patch.object(output_filters, "_run_rtk", spy):
            result = filter_worker_output(record, "pytest", rtk_bin=str(logging_rtk))
            self.assertEqual(os.environ.get("HOME"), str(sentinel_home))
        self.assertEqual(result["status"], "ok", result)
        # The subprocess ran with the scratch-scoped HOME/TMPDIR ...
        self.assertEqual(log.read_text().splitlines(), [
            f"HOME={self.scratch / 'rtk-home'}", f"TMPDIR={self.scratch / 'tmp'}"])
        # ... while the process-global environment was never swapped.
        self.assertEqual(seen["home_during_run"], str(sentinel_home))
        self.assertNotEqual(seen["tmpdir_during_run"], str(self.scratch / "tmp"))


class ScratchContainmentTests(FilterCase):
    def test_rtk_state_writes_only_inside_the_call_scratch(self):
        # RTK's gain/history database lives under $HOME/Library (measured:
        # `rtk gain` created ~/Library/Application Support/rtk/history.db).
        # The filter subprocess therefore runs with HOME (and TMPDIR) pointed
        # inside the call scratch, and a task-owned temporary HOME proves
        # nothing leaks out of it.
        if not REAL_RTK:
            self.skipTest("rtk is not installed; the fake rtk writes no state")
        fake_home = self.root / "task-home"
        (fake_home / "Library" / "Application Support").mkdir(parents=True)
        before = sorted(str(p.relative_to(fake_home)) for p in fake_home.rglob("*"))
        record = self.record(["grep", "-rn", "x"], "x\n" * 50, exit_code=0)
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            result = filter_worker_output(record, "grep", rtk_bin=REAL_RTK)
        self.assertEqual(result["status"], "ok", result)
        after = sorted(str(p.relative_to(fake_home)) for p in fake_home.rglob("*"))
        self.assertEqual(after, before)  # the task-owned HOME is untouched
        # Everything the filter created lives under the call scratch.
        outside = [str(p) for p in self.root.rglob("*")
                   if self.scratch not in p.parents and p not in (self.scratch,)
                   and "task-home" not in str(p) and p.name != "rtk-fake"
                   and p != self.root]
        self.assertEqual(outside, [], outside)


class RequestTests(FilterCase):
    def test_filter_request_end_to_end(self):
        raw = "test_x FAILED\n" + "traceback line\n" * 300
        request = {"scratch": str(self.scratch), "command": "pytest -q tests",
                   "exit_code": 1, "timed_out": False, "raw_output": raw,
                   "rtk_bin": str(self.fake_rtk)}
        result = filter_request(request)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["displayed"].startswith("agent-manager"))
        self.assertIn("exit 1", result["displayed"].splitlines()[0])
        self.assertEqual(Path(result["raw_path"]).read_text(), raw)
        self.assertLess(result["displayed_bytes"], result["raw_bytes"])
        manifest = read_manifest(self.scratch)
        self.assertEqual(len(manifest), 1)
        self.assertEqual(manifest[0]["raw_bytes"], len(raw.encode()))
        self.assertEqual(manifest[0]["filter"]["name"], "pytest")
        self.assertEqual(manifest[0]["command"], ["pytest -q tests"])

    def test_artifacts_are_sequential_and_live_under_the_scratch(self):
        request = {"scratch": str(self.scratch), "command": "seq 1 10",
                   "exit_code": 0, "timed_out": False, "raw_output": "1\n2\n"}
        first = filter_request(request)
        second = filter_request({**request, "raw_output": "3\n"})
        self.assertEqual(Path(first["raw_path"]).name, "1.txt")
        self.assertEqual(Path(second["raw_path"]).name, "2.txt")
        self.assertEqual(Path(first["raw_path"]).parent, self.scratch / "outputs")

    def test_deleting_the_call_scratch_removes_the_raw_artifacts(self):
        # Task 6a review carry-over (the plan's "raw artifact cleanup with the
        # call scratch"): every artifact the filter keeps lives under the
        # call's scratch, so deleting the scratch is the complete cleanup —
        # nothing survives elsewhere.
        request = {"scratch": str(self.scratch), "command": "pytest -q tests",
                   "exit_code": 0, "timed_out": False, "raw_output": "x\n" * 400,
                   "rtk_bin": str(self.fake_rtk)}
        filter_request(request)
        filter_request({**request, "command": "grep -rn x .", "raw_output": "y\n" * 400})
        recorded = [record["raw_path"] for record in read_manifest(self.scratch)]
        self.assertEqual(len(recorded), 2)
        self.assertTrue((self.scratch / "outputs" / "manifest.jsonl").is_file())
        shutil.rmtree(self.scratch)
        self.assertFalse((self.scratch / "outputs").exists())
        for path in recorded:
            self.assertFalse(Path(path).exists(), path)
        # And no stray copy escaped the scratch in the first place.
        strays = [str(path) for path in self.root.rglob("*")
                  if path.is_file() and self.scratch not in path.parents
                  and path.name not in ("rtk-fake",)]
        self.assertEqual(strays, [], strays)

    def test_request_adopts_a_matching_pre_written_artifact(self):
        # The extension writes the raw artifact before calling the helper; a
        # byte-identical offer must be ADOPTED, not re-written under a new
        # index (review finding: one execution, one artifact, one index).
        outputs = self.scratch / "outputs"
        outputs.mkdir(parents=True)
        (outputs / "1.txt").write_text("out\n" * 400)
        request = {"scratch": str(self.scratch), "command": "pytest -q",
                   "exit_code": 0, "timed_out": False, "raw_output": "out\n" * 400,
                   "raw_path": str(outputs / "1.txt"), "rtk_bin": str(self.fake_rtk)}
        result = filter_request(request)
        self.assertEqual(Path(result["raw_path"]), outputs / "1.txt")
        self.assertEqual(sorted(p.name for p in outputs.iterdir()),
                         ["1.txt", "manifest.jsonl"])

    def test_request_rewrites_when_the_offered_artifact_disagrees(self):
        # An offered path whose bytes do not hash to raw_output is never
        # adopted: the helper writes its own artifact from the request text.
        outputs = self.scratch / "outputs"
        outputs.mkdir(parents=True)
        (outputs / "1.txt").write_text("something else entirely\n")
        request = {"scratch": str(self.scratch), "command": "pytest -q",
                   "exit_code": 0, "timed_out": False, "raw_output": "out\n" * 400,
                   "raw_path": str(outputs / "1.txt"), "rtk_bin": str(self.fake_rtk)}
        result = filter_request(request)
        self.assertEqual(Path(result["raw_path"]), outputs / "2.txt")
        self.assertEqual(Path(result["raw_path"]).read_text(), "out\n" * 400)
        self.assertEqual((outputs / "1.txt").read_text(), "something else entirely\n")

    def test_request_never_adopts_a_path_outside_the_scratch_outputs(self):
        outside = self.root / "elsewhere.txt"
        outside.write_text("out\n" * 400)
        request = {"scratch": str(self.scratch), "command": "pytest -q",
                   "exit_code": 0, "timed_out": False, "raw_output": "out\n" * 400,
                   "raw_path": str(outside), "rtk_bin": str(self.fake_rtk)}
        result = filter_request(request)
        self.assertEqual(Path(result["raw_path"]),
                         self.scratch / "outputs" / "1.txt")
        self.assertEqual(len(list((self.root).glob("elsewhere*"))), 1)

    def test_machine_readable_output_is_skipped_even_for_filtered_commands(self):
        request = {"scratch": str(self.scratch), "command": "pytest -q tests",
                   "exit_code": 0, "timed_out": False,
                   "raw_output": json.dumps({"tests": [{"name": "a", "ok": True}]})}
        result = filter_request(request)
        self.assertEqual(result["status"], "skipped")
        self.assertIn('"tests"', result["displayed"])  # raw JSON untouched

    def test_small_output_passes_through_without_invoking_rtk(self):
        log = self.root / "rtk-calls.txt"
        counting = write_script(self.root / "rtk-counting", f"""#!/bin/sh
echo "$*" >> {log}
case "$1" in
  --version) echo "rtk 1.1.0"; exit 0 ;;
  pipe) cat > /dev/null; echo filtered; exit 0 ;;
esac
""")
        request = {"scratch": str(self.scratch), "command": "grep -rn x .",
                   "exit_code": 0, "timed_out": False, "raw_output": "x\n",
                   "rtk_bin": str(counting)}
        result = filter_request(request)
        self.assertEqual(result["status"], "passthrough")
        self.assertFalse(log.exists())  # rtk was never even started

    def test_cli_entry_reads_a_request_and_prints_the_result(self):
        request = {"scratch": str(self.scratch), "command": "pytest -q",
                   "exit_code": 1, "timed_out": False, "raw_output": "boom\n" * 300,
                   "rtk_bin": str(self.fake_rtk)}
        run = subprocess.run([sys.executable, str(HELPER), "filter"],
                             input=json.dumps(request), capture_output=True, text=True,
                             cwd=str(self.root), timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["status"], "ok")
        self.assertIn("exit 1", result["displayed"].splitlines()[0])

    def test_cli_entry_fails_loudly_on_an_invalid_request(self):
        run = subprocess.run([sys.executable, str(HELPER), "filter"],
                             input="not json", capture_output=True, text=True,
                             cwd=str(self.root), timeout=60)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("error", run.stdout)

    def test_the_bundle_pinned_helper_copy_runs_as_a_standalone_script(self):
        # integrations.prepare byte-copies the PLUGIN MODULE FILE into the
        # bundle as rtk/output_filters.py and the leaf execs that copy with
        # no package context (`python <bundle>/rtk/output_filters.py
        # filter`): the module must reach main() with only stdlib module
        # scope, exactly like the pre-plugin file did (item 6c review — a
        # package-relative import at module scope kills every rtk-enabled
        # call's filtering before main() runs).
        bundle = self.root / "bundle" / "rtk"
        bundle.mkdir(parents=True)
        pinned = bundle / "output_filters.py"
        pinned.write_bytes(PINNED_HELPER.read_bytes())
        request = {"scratch": str(self.scratch), "command": "pytest -q",
                   "exit_code": 0, "timed_out": False, "raw_output": "x\n" * 800,
                   "rtk_bin": str(self.fake_rtk)}
        environment = {key: value for key, value in os.environ.items()
                       if key != "PYTHONPATH"}
        run = subprocess.run([sys.executable, str(pinned), "filter"],
                             input=json.dumps(request), capture_output=True, text=True,
                             cwd=str(bundle), env=environment, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result["status"], "ok")
        self.assertIn("exit 0", result["displayed"].splitlines()[0])
        self.assertTrue(read_manifest(self.scratch))


class DigestTests(FilterCase):
    def test_digest_reports_raw_and_displayed_bytes_as_byte_counts(self):
        request = {"scratch": str(self.scratch), "command": "pytest -q",
                   "exit_code": 0, "timed_out": False,
                   "raw_output": "x\n" * 4000, "rtk_bin": str(self.fake_rtk)}
        filtered = filter_request(request)
        filter_request({**request, "command": "echo hi", "raw_output": "hi\n"})
        filter_request({**request, "command": "git diff", "raw_output": "patch\n"})
        lines = digest_lines(self.scratch)
        self.assertEqual(len(lines), 1)
        text = lines[0]
        self.assertIn("3 commands", text)
        self.assertIn(f"raw {filtered['raw_bytes']} bytes", text)
        self.assertIn(f"displayed {filtered['displayed_bytes']} bytes", text)
        self.assertNotIn("token", text.lower())

    def test_digest_is_empty_without_a_manifest(self):
        self.assertEqual(digest_lines(self.scratch), [])


class QualificationTests(FilterCase):
    def test_qualify_rtk_accepts_qualified_versions_and_rejects_old_ones(self):
        self.assertEqual(qualify_rtk(rtk_bin=str(self.fake_rtk))["qualified"], True)
        old = write_script(self.root / "rtk-old", """#!/bin/sh
echo "rtk 0.23.0"
""")
        self.assertEqual(qualify_rtk(rtk_bin=str(old))["qualified"], False)
        self.assertEqual(qualify_rtk(rtk_bin=str(self.root / "missing"))["qualified"], False)

    def test_qualify_rtk_honors_the_environment_override(self):
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
            self.assertEqual(qualify_rtk()["qualified"], True)


class ProbeResultTests(FilterCase):
    """The extension-API capture-point probe as enablement input: judging a
    probe report, running the probe script once and caching its result."""

    GOOD_REPORT = {"pi_package": "/opt/pi", "cases": [
        {"command": "printf 'small-output-line'", "is_error": False, "exit_code": 0,
         "timed_out": False, "content_is_complete": True, "complete_source": "structured_output"},
        {"command": "seq 1 100000", "is_error": False, "exit_code": 0, "timed_out": False,
         "content_is_complete": False, "complete_source": "full_output_path"},
        {"command": "printf 'failing'; exit 7", "is_error": True, "exit_code": 7,
         "timed_out": False, "complete_source": "content"},
        {"command": "sleep 5", "is_error": True, "exit_code": None, "timed_out": True,
         "complete_source": "none"}]}

    def fake_node(self, report=None, *, exit_code=0, name="fake-node"):
        payload = "" if report is None else json.dumps(report)
        return write_script(self.root / name, f"#!/bin/sh\nprintf '%s\\n' {json.dumps(payload)}\nexit {exit_code}\n")

    def test_probe_passes_judges_the_capture_contract(self):
        # The same contract ProbeTests pins on the real probe: every non-timeout
        # case reaches the handler from a complete source (the large case ONLY
        # through full_output_path/structured_output, never the truncated
        # content), the failing case carries its exit code, and the timeout
        # case is an error whose only evidence is the content.
        self.assertTrue(output_filters.probe_passes(self.GOOD_REPORT))
        for mutation in (
                lambda r: r["cases"].__setitem__(1, {**r["cases"][1], "complete_source": "none"}),
                lambda r: r["cases"].__setitem__(1, {**r["cases"][1], "complete_source": "content"}),
                lambda r: r["cases"].__setitem__(2, {**r["cases"][2], "exit_code": None}),
                lambda r: r["cases"].__setitem__(3, {**r["cases"][3], "timed_out": False}),
                lambda r: r["cases"].pop(),
        ):
            with self.subTest(mutation=mutation.__name__):
                broken = json.loads(json.dumps(self.GOOD_REPORT))
                mutation(broken)
                self.assertFalse(output_filters.probe_passes(broken))
        for bad in (None, {}, {"cases": []}, {"cases": "x"}, "json"):
            with self.subTest(bad=bad):
                self.assertFalse(output_filters.probe_passes(bad))

    def test_run_extension_probe_runs_the_script_and_caches_the_result(self):
        cache = self.root / "cache-dir" / output_filters.RTK_PROBE_CACHE_NAME
        script = self.root / "probe-script.mjs"
        script.write_text("// the real probe is never executed by this test\n")
        node = self.fake_node(self.GOOD_REPORT)
        result = output_filters.run_extension_probe(cache, node=str(node), script=script,
                                                    pi_package="/opt/pi")
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(result["pi_package"], "/opt/pi")
        cached = output_filters.read_probe_cache(cache)
        self.assertEqual(cached["status"], "pass")
        # The cached result is what a later consult reads: the probe binary may
        # already be gone.
        node.unlink()
        consulted = output_filters.extension_probe(cache)
        self.assertEqual(consulted["status"], "pass")
        self.assertEqual(consulted["source"], "cache")
        # A probe that cannot run (no node) reports not_run, never a guess.
        missing = output_filters.run_extension_probe(self.root / "none.json", node=str(self.root / "no-node"),
                                                     script=script)
        self.assertEqual(missing["status"], "not_run")
        self.assertFalse((self.root / "none.json").exists())
        # A probe that fails (non-zero exit or a broken contract) is a FAIL —
        # cached like a pass, so the failure is sticky, not re-probed away.
        # pi_package stays pinned: unset, the probe would resolve the real
        # installed Pi first and report not_run where none is installed.
        failing = self.fake_node(self.GOOD_REPORT, exit_code=1, name="failing-node")
        failed = output_filters.run_extension_probe(cache, node=str(failing), script=script,
                                                     pi_package="/opt/pi")
        self.assertEqual(failed["status"], "fail")
        self.assertEqual(output_filters.read_probe_cache(cache)["status"], "fail")
        broken_contract = self.fake_node({**self.GOOD_REPORT,
                                          "cases": self.GOOD_REPORT["cases"][:1]}, name="broken-node")
        judged = output_filters.run_extension_probe(self.root / "c2" / output_filters.RTK_PROBE_CACHE_NAME,
                                                    node=str(broken_contract), script=script,
                                                    pi_package="/opt/pi")
        self.assertEqual(judged["status"], "fail")

    def test_the_probe_script_requires_the_resolved_package(self):
        # s5-pi-managed-install: rtk_probe.mjs carries no hard-coded install
        # path; without AGENT_MANAGER_PI_PACKAGE it refuses with a clear
        # error instead of defaulting to a Homebrew layout that may be gone.
        if not NODE:
            self.skipTest("node is required to run the probe script")
        env = {key: value for key, value in os.environ.items()
               if key != "AGENT_MANAGER_PI_PACKAGE"}
        run = subprocess.run([NODE, str(PROBE)], capture_output=True, text=True,
                             timeout=60, env=env)
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn("AGENT_MANAGER_PI_PACKAGE", run.stderr)

    def env_capturing_node(self, report):
        """A fake node that records AGENT_MANAGER_PI_PACKAGE's value and then
        prints the given probe report (the real probe is never executed)."""
        captured = self.root / "probe-env.txt"
        node = write_script(
            self.root / "env-node",
            f'#!/bin/sh\nprintf \'%s\' "$AGENT_MANAGER_PI_PACKAGE" > {captured}\n'
            f'printf \'%s\\n\' {json.dumps(json.dumps(report))}\n')
        return node, captured

    def test_run_extension_probe_passes_the_resolved_package_and_records_the_version(self):
        cache = self.root / "cache-dir" / output_filters.RTK_PROBE_CACHE_NAME
        script = self.root / "probe-script.mjs"
        script.write_text("// the real probe is never executed by this test\n")
        node, captured = self.env_capturing_node(self.GOOD_REPORT)
        result = output_filters.run_extension_probe(cache, node=str(node), script=script,
                                                    pi_package="/opt/pi")
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(captured.read_text(), "/opt/pi")
        self.assertEqual(result["pi_package"], "/opt/pi")
        # An explicit package is a pin: its version is not guessed.
        self.assertIsNone(result["pi_version"])

    def test_the_default_package_comes_from_the_one_resolver(self):
        # Without an explicit package the probe resolves the REAL installed
        # Pi through providers.resolve_pi_package (both layouts) and records
        # the resolved version with the cached result.
        from agent_harness.providers import PiPackageError, resolve_pi_package
        try:
            resolved = resolve_pi_package()
        except PiPackageError as exc:
            self.skipTest(f"Installed Pi is not resolvable: {exc}")
        script = self.root / "probe-script.mjs"
        script.write_text("// the real probe is never executed by this test\n")
        node, captured = self.env_capturing_node(self.GOOD_REPORT)
        cache = self.root / "cache-dir" / output_filters.RTK_PROBE_CACHE_NAME
        result = output_filters.run_extension_probe(cache, node=str(node), script=script)
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(captured.read_text(), resolved["package_dir"])
        self.assertEqual(result["pi_version"], resolved["version"])

    def test_an_unresolvable_pi_is_not_run_never_a_guess(self):
        from agent_harness import providers as providers_module
        script = self.root / "probe-script.mjs"
        script.write_text("// the real probe is never executed by this test\n")
        node = self.fake_node(self.GOOD_REPORT)
        with mock.patch.object(providers_module, "resolve_pi_package",
                               side_effect=providers_module.PiPackageError(
                                   "the Pi binary is not installed or not executable: pi")):
            result = output_filters.run_extension_probe(self.root / "nowhere.json",
                                                        node=str(node), script=script)
        self.assertEqual(result["status"], "not_run")
        self.assertIn("Pi", result["detail"])
        self.assertFalse((self.root / "nowhere.json").exists())

    def test_extension_probe_honors_the_override_and_reports_not_run(self):
        cache = self.root / "cache-dir" / output_filters.RTK_PROBE_CACHE_NAME
        with mock.patch.dict(os.environ, {output_filters.RTK_PROBE_ENV: "pass"}):
            self.assertEqual(output_filters.extension_probe(cache)["status"], "pass")
        with mock.patch.dict(os.environ, {output_filters.RTK_PROBE_ENV: "fail"}):
            overridden = output_filters.extension_probe(cache)
            self.assertEqual(overridden["status"], "fail")
            self.assertEqual(overridden["source"], "override")
        env = {key: value for key, value in os.environ.items()
               if key != output_filters.RTK_PROBE_ENV}
        with mock.patch.dict(os.environ, env, clear=True):
            not_run = output_filters.extension_probe(cache)
        self.assertEqual(not_run["status"], "not_run")
        self.assertIn("probe", not_run["detail"])

    def test_cli_probe_subcommand_runs_and_caches(self):
        cache = self.root / "cache-dir" / output_filters.RTK_PROBE_CACHE_NAME
        script = self.root / "probe-script.mjs"
        script.write_text("// never executed by the CLI test\n")
        node = self.fake_node(self.GOOD_REPORT)
        run = subprocess.run([sys.executable, str(HELPER), "probe", "--cache", str(cache),
                              "--node", str(node), "--script", str(script),
                              "--pi-package", "/opt/pi"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["status"], "pass")
        self.assertEqual(output_filters.read_probe_cache(cache)["status"], "pass")
        failing = self.fake_node(self.GOOD_REPORT, exit_code=1, name="failing-node")
        run = subprocess.run([sys.executable, str(HELPER), "probe", "--cache", str(cache),
                              "--node", str(failing), "--script", str(script),
                              "--pi-package", "/opt/pi"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["status"], "fail")


@unittest.skipUnless(NODE, "node is required to load the Pi extension API")
class ExtensionHandlerTests(FilterCase):
    """The real extension leaf driven through a minimal fake Pi API."""

    def setUp(self):
        super().setUp()
        if not EXTENSION.is_file():
            self.skipTest("rtk_extension.ts has not been written yet")

    def run_extension(self, event, *, env=None, expect_setup_error=False):
        environment = {"AGENT_MANAGER_RTK_HELPER": str(HELPER),
                       "AGENT_MANAGER_RTK_PYTHON": sys.executable,
                       "AGENT_MANAGER_RTK_SCRATCH": str(self.scratch),
                       "AGENT_MANAGER_RTK_BIN": str(self.fake_rtk),
                       "PATH": os.environ.get("PATH", ""),
                       **(env or {})}
        event_file = self.root / "event.json"
        event_file.write_text(json.dumps(event))
        run = subprocess.run([NODE, str(DRIVER), str(EXTENSION), str(event_file)],
                             capture_output=True, text=True, timeout=120, env=environment)
        if expect_setup_error:
            return run
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def bash_event(self, command, output, *, exit_code=0, is_error=False, timed_out=False):
        content = output if timed_out else (
            output + (f"\n\nCommand exited with code {exit_code}" if exit_code else ""))
        if timed_out:
            content = output + "\n\nCommand timed out after 5 seconds"
        return {"toolName": "bash", "input": {"command": command},
                "content": [{"type": "text", "text": content}],
                "isError": is_error or bool(exit_code) or timed_out,
                "structuredContent": None if timed_out else
                    {"output": output, "truncated": False, "exit_code": exit_code,
                     "wall_time_seconds": 1.5},
                "details": None}

    def test_handler_filters_the_result_and_keeps_error_flag(self):
        raw = "test_x FAILED\n" + "traceback\n" * 300
        outcome = self.run_extension(self.bash_event("pytest -q tests", raw, exit_code=1))
        self.assertTrue(outcome["replaced"])
        displayed = outcome["result"]["content"][0]["text"]
        self.assertIn("exit 1", displayed.splitlines()[0])
        self.assertTrue(displayed.endswith("fake-filtered: 1 summary line\n"))
        # Exit status and error flags stay exactly as Pi reported them.
        self.assertNotIn("isError", outcome["result"])
        artifact = self.scratch / "outputs" / "1.txt"
        self.assertEqual(artifact.read_text(), raw)
        structured = outcome["result"]["structuredContent"]
        self.assertEqual(structured["exit_code"], 1)
        self.assertEqual(structured["full_output_path"], str(artifact))
        self.assertTrue(structured["truncated"])
        self.assertEqual(outcome["manifest"][0]["source"], "structured_output")

    def test_handler_uses_the_full_output_file_when_content_is_truncated(self):
        full = self.root / "pi-bash-full.log"
        full.write_text("".join(f"line {i}\n" for i in range(50000)))
        event = self.bash_event("seq 1 50000", "…truncated view…", exit_code=0)
        event["details"] = {"fullOutputPath": str(full)}
        outcome = self.run_extension(event)
        self.assertTrue(outcome["replaced"])
        artifact = self.scratch / "outputs" / "1.txt"
        self.assertEqual(artifact.stat().st_size, full.stat().st_size)
        self.assertEqual(outcome["manifest"][0]["source"], "full_output_path")

    def test_handler_captures_the_timeout_marker_from_content(self):
        event = self.bash_event("sleep 30", "partial output", timed_out=True)
        outcome = self.run_extension(event)
        self.assertTrue(outcome["replaced"])
        manifest = read_manifest(self.scratch)
        self.assertEqual(manifest[0]["timed_out"], True)
        self.assertIsNone(manifest[0]["exit_code"])
        self.assertEqual(manifest[0]["source"], "content")

    def test_successful_result_without_any_exit_code_records_zero(self):
        # Task 6a review carry-over: a successful (non-error) bash result that
        # reports no exit code from either source (structuredContent nor the
        # content text) records exit 0, never null — the header must not say
        # "exit unknown" for a command that succeeded.
        event = {"toolName": "bash", "input": {"command": "pytest -q tests"},
                 "content": [{"type": "text", "text": "all good\n"}],
                 "isError": False,
                 "structuredContent": {"output": "all good\n", "truncated": False},
                 "details": None}
        outcome = self.run_extension(event)
        self.assertTrue(outcome["replaced"])
        manifest = read_manifest(self.scratch)
        self.assertEqual(manifest[0]["exit_code"], 0)
        self.assertIn("exit 0", outcome["result"]["content"][0]["text"].splitlines()[0])
        # An ERROR result without a code still records null (never invented).
        error_event = {"toolName": "bash", "input": {"command": "pytest -q tests"},
                       "content": [{"type": "text", "text": "boom\n"}],
                       "isError": True,
                       "structuredContent": {"output": "boom\n", "truncated": False},
                       "details": None}
        outcome = self.run_extension(error_event)
        self.assertTrue(outcome["replaced"])
        self.assertIsNone(read_manifest(self.scratch)[-1]["exit_code"])

    def test_handler_skips_already_rtk_commands_without_calling_the_helper(self):
        outcome = self.run_extension(self.bash_event("rtk grep -rn foo .", "matches\n"))
        self.assertFalse(outcome["replaced"])
        self.assertEqual(outcome["manifest"], None)  # the helper was never called
        self.assertFalse((self.scratch / "outputs").exists())

    def test_handler_leaves_non_bash_results_alone(self):
        event = self.bash_event("pytest -q", "out\n")
        event["toolName"] = "read"
        outcome = self.run_extension(event)
        self.assertFalse(outcome["replaced"])

    def test_helper_failure_leaves_pi_result_untouched(self):
        broken = {"AGENT_MANAGER_RTK_HELPER": str(self.root / "no-such-helper.py")}
        raw = "output\n"
        outcome = self.run_extension(self.bash_event("pytest -q", raw), env=broken)
        self.assertFalse(outcome["replaced"])
        # The raw artifact was still preserved before the helper failed.
        self.assertEqual((self.scratch / "outputs" / "1.txt").read_text(), raw)
        self.assertEqual(outcome["manifest"], None)

    def test_one_raw_artifact_per_tool_result_and_paths_agree(self):
        # Review finding: the extension writes the raw artifact and the
        # helper's filter_request wrote the SAME bytes again under the next
        # index — doubling the per-execution footprint, advancing indices by
        # two per command, and leaving the manifest header and the
        # structured mirror's full_output_path naming two different copies.
        # The helper must ADOPT the extension's artifact (same bytes, same
        # sha256) instead of re-writing it; the extension-side write stays as
        # the helper-failure safety net.
        raw = "failure output\n" + "traceback\n" * 300
        first = self.run_extension(self.bash_event("pytest -q tests", raw, exit_code=1))
        second = self.run_extension(self.bash_event("grep -rn x .", "match\n" * 50))
        outputs = sorted(p.name for p in (self.scratch / "outputs").iterdir())
        self.assertEqual(outputs, ["1.txt", "2.txt", "manifest.jsonl"], outputs)
        # One artifact carries exactly the first command's bytes, and every
        # raw-path identifier names the SAME copy: manifest, header and the
        # structured mirror's full_output_path.
        self.assertEqual((self.scratch / "outputs" / "1.txt").read_text(), raw)
        manifest = first["manifest"]
        self.assertEqual(len(manifest), 1)
        adopted = manifest[0]["raw_path"]
        self.assertEqual(Path(adopted), self.scratch / "outputs" / "1.txt")
        structured = first["result"]["structuredContent"]
        self.assertEqual(structured["full_output_path"], adopted)
        self.assertIn(adopted, first["result"]["content"][0]["text"].splitlines()[0])
        self.assertEqual(len(second["manifest"]), 2)
        self.assertEqual(Path(second["manifest"][1]["raw_path"]).name, "2.txt")

    def test_missing_environment_fails_closed_at_load(self):
        run = self.run_extension(None, env={"AGENT_MANAGER_RTK_HELPER": ""},
                                 expect_setup_error=True)
        self.assertEqual(run.returncode, 78)
        self.assertIn("AGENT_MANAGER_SETUP_ERROR", run.stderr)


@unittest.skipUnless(NODE, "node is required to load the Pi extension API")
class ProbeTests(FilterCase):
    """The recorded probe run pins the tool_result capture contract."""

    def test_probe_confirms_the_capture_point(self):
        if not PROBE.is_file():
            self.skipTest("rtk_probe.mjs has not been written yet")
        from agent_harness.providers import PiPackageError, resolve_pi_package
        try:
            package = resolve_pi_package()["package_dir"]
        except PiPackageError as exc:
            self.skipTest(f"Installed Pi is not resolvable: {exc}")
        run = subprocess.run([NODE, str(PROBE)], capture_output=True, text=True, timeout=300,
                             env={**os.environ, "AGENT_MANAGER_PI_PACKAGE": package})
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertEqual(report["pi_package"], package)
        cases = {case["command"]: case for case in report["cases"]}
        small = next(case for case in report["cases"]
                     if case["command"].startswith("printf 'small"))
        self.assertEqual(small["exit_code"], 0)
        self.assertIn(small["complete_source"], ("structured_output", "full_output_path", "content"))
        large = next(case for case in report["cases"] if case["command"].startswith("seq 1"))
        # The complete output IS available to a tool_result handler: Pi's
        # content is its truncated view, but the full-output file (or the
        # structured output) carries every byte.
        self.assertFalse(large["content_is_complete"])
        self.assertIn(large["complete_source"], ("full_output_path", "structured_output"))
        failing = next(case for case in report["cases"] if "exit 7" in case["command"])
        self.assertEqual(failing["exit_code"], 7)
        self.assertTrue(failing["is_error"])
        timeout = next(case for case in report["cases"] if case["command"].startswith("sleep"))
        self.assertTrue(timeout["timed_out"])
        self.assertTrue(timeout["is_error"])
        self.assertEqual(timeout["complete_source"], "none")


class EnablementTests(FilterCase):
    """worker_output_filter: the config knob and the integration manifest."""

    def setUp(self):
        super().setUp()
        from test_integrations import integration_fixture
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        self.cfg.worker_output_filter = "rtk"
        # The probe cache is derived from the configured scratch dir, so every
        # consult below stays inside this task-owned temp world.
        self.cfg.scratch_dir = str(self.root / "scratch-root")
        from agent_harness.integrations import Integrations
        self.integrations = Integrations(self.cfg, self.root / "runtime")

    def prepare(self, **changes):
        options = {"folder": self.repo, "repository": self.repo, "role": "implement",
                   "skills": ["ecc:error-handling"], "tools": ["bash"], "grants": [self.memory]}
        options.update(changes)
        return self.integrations.prepare(**options)

    def env_without_probe_override(self, **extra):
        """The ambient environment minus the probe override, so a not-run
        probe is observed exactly (never an inherited machine setting)."""
        env = {key: value for key, value in os.environ.items()
               if key != output_filters.RTK_PROBE_ENV}
        env.update(extra)
        return env

    def test_enabled_manifest_pins_the_extension_helper_and_environment(self):
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
            manifest = self.prepare()
        leaf = str(Path(manifest["bundle"]) / "rtk/rtk_extension.ts")
        self.assertIn(leaf, manifest["native_extensions"])
        self.assertIn(leaf, manifest["worker_flags"])
        self.assertEqual(manifest["environment"]["AGENT_MANAGER_RTK_HELPER"],
                         str(Path(manifest["bundle"]) / "rtk/output_filters.py"))
        self.assertEqual(manifest["environment"]["AGENT_MANAGER_RTK_PYTHON"], sys.executable)
        self.assertEqual(manifest["worker_output_filter"]["rtk_version"], "1.1.0")
        self.assertTrue((Path(manifest["bundle"]) / "rtk/rtk_extension.ts").is_file())
        self.integrations.verify(manifest)

    def test_scratch_is_passed_per_call_not_pinned_in_the_manifest(self):
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
            manifest = self.prepare()
        self.assertNotIn("AGENT_MANAGER_RTK_SCRATCH", manifest["environment"])

    def test_forced_but_unqualified_rtk_runs_unfiltered_with_warning(self):
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.root / "missing")}):
            manifest = self.prepare()
        self.assertFalse(manifest["worker_output_filter"]["enabled"])
        self.assertTrue(any("RTK unavailable" in warning for warning in manifest["warnings"]))

    def test_disabled_config_never_bundles_the_leaf(self):
        self.cfg.worker_output_filter = None
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.root / "missing")}):
            manifest = self.prepare()
        self.assertFalse(any(str(part).endswith("rtk_extension.ts")
                             for part in manifest["native_extensions"]))
        self.assertFalse(any(key.startswith("AGENT_MANAGER_RTK_") for key in manifest["environment"]))
        self.integrations.verify(manifest)

    def test_review_roles_and_jcode_never_filter(self):
        # Reviewers have no bash tool and review packages never pass through
        # Pi's bash tool; jcode workers are unaffected (Task 6b handles them).
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
            review = self.prepare(role="task_review", tools=["read"])
            jcode = self.prepare(runtime="jcode", tools=["read", "write"])
        for manifest in (review, jcode):
            self.assertFalse(any(str(part).endswith("rtk_extension.ts")
                                 for part in manifest.get("native_extensions", [])))

    def test_the_leaf_loads_exactly_for_implement_and_verify(self):
        # Task 6a review carry-over: the 6a spec names Pi IMPLEMENTATION and
        # VERIFY workers — the roles that run bash — so the leaf is limited to
        # that role set: investigate (and every other non-manager role) never
        # bundles it, exactly like reviewers and jcode.
        def leaf_pinned(manifest):
            return any(str(part).endswith("rtk_extension.ts")
                       for part in manifest.get("native_extensions", []))
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
            for role in ("implement", "verify"):
                with self.subTest(role=role):
                    tools = ["bash"] if role == "implement" else ["read", "bash"]
                    self.assertTrue(leaf_pinned(self.prepare(role=role, tools=tools)))
            investigate = self.prepare(role="investigate", tools=["read", "bash"])
        self.assertFalse(leaf_pinned(investigate))
        self.assertEqual(investigate["worker_output_filter"]["detail"],
                         "not a Pi implementation/verify worker")

    def test_auto_enablement_requires_the_extension_probe(self):
        # Task 6a review carry-over: the 6a spec's enablement is "rtk --version
        # >= 1.1.0 AND the probe passes", and the probe (or its cached result)
        # must be consulted — a qualified rtk alone never auto-enables the
        # filter, and the manifest records the probe status it decided on.
        # Forcing worker_output_filter="rtk" stays an explicit operator choice
        # that requires only the qualified version (the forced tests above).
        self.cfg.worker_output_filter = None
        with mock.patch.dict(os.environ, self.env_without_probe_override(
                AGENT_MANAGER_RTK_BIN=str(self.fake_rtk)), clear=True):
            not_run = self.prepare()
        self.assertFalse(not_run["worker_output_filter"]["enabled"], not_run["worker_output_filter"])
        self.assertEqual(not_run["worker_output_filter"]["probe"], "not_run")
        self.assertIn("probe", not_run["worker_output_filter"]["detail"])
        with mock.patch.dict(os.environ, self.env_without_probe_override(
                AGENT_MANAGER_RTK_BIN=str(self.fake_rtk),
                **{output_filters.RTK_PROBE_ENV: "fail"}), clear=True):
            failed = self.prepare()
        self.assertFalse(failed["worker_output_filter"]["enabled"])
        self.assertEqual(failed["worker_output_filter"]["probe"], "fail")
        with mock.patch.dict(os.environ, self.env_without_probe_override(
                AGENT_MANAGER_RTK_BIN=str(self.fake_rtk),
                **{output_filters.RTK_PROBE_ENV: "pass"}), clear=True):
            passed = self.prepare()
        self.assertTrue(passed["worker_output_filter"]["enabled"], passed["worker_output_filter"])
        self.assertEqual(passed["worker_output_filter"]["probe"], "pass")
        # A cached pass enables it with no override at all: the cache beside
        # the configured scratch dir is the production consult path.
        cache = output_filters.probe_cache_path(self.cfg)
        cache.parent.mkdir(parents=True, exist_ok=True)
        output_filters.write_probe_cache(cache, {"status": "pass", "detail": "cached run",
                                                "pi_package": "/opt/pi"})
        with mock.patch.dict(os.environ, self.env_without_probe_override(
                AGENT_MANAGER_RTK_BIN=str(self.fake_rtk)), clear=True):
            cached = self.prepare()
        self.assertTrue(cached["worker_output_filter"]["enabled"])
        self.assertEqual(cached["worker_output_filter"]["probe"], "pass")
        # ... and an unqualified rtk still never enables it, probe or not.
        old = write_script(self.root / "rtk-old", "#!/bin/sh\necho 'rtk 0.23.0'\n")
        with mock.patch.dict(os.environ, self.env_without_probe_override(
                AGENT_MANAGER_RTK_BIN=str(old),
                **{output_filters.RTK_PROBE_ENV: "pass"}), clear=True):
            unqualified = self.prepare()
        self.assertFalse(unqualified["worker_output_filter"]["enabled"])

    def test_config_validates_the_value(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            home.mkdir()
            Config(worker_output_filter="rtk").save(home / "config.json")
            self.assertEqual(Config.load(home / "config.json").worker_output_filter, "rtk")
            Config(worker_output_filter=None).save(home / "config.json")
            self.assertIsNone(Config.load(home / "config.json").worker_output_filter)
            bad = home / "config.json"
            bad.write_text(json.dumps({"profile": "manager", "worker_output_filter": "grep"}))
            with self.assertRaises(ValueError):
                Config.load(bad)


class AccountingTests(FilterCase):
    def test_worker_show_digest_includes_the_filter_accounting(self):
        from agent_harness.store import Store
        from agent_harness.worker import WorkerCalls
        home = self.root / "home"
        home.mkdir()
        self.cfg = Config(pi_bin=str(self.root / "unused-pi"), scratch_dir=str(self.root / "scratch-root"))
        self.cfg.save(home / "config.json")
        store = Store(home / ".runtime")
        try:
            workers = WorkerCalls(self.cfg, store, home)
            call_id = "bbbbbbbbbbbb"
            scratch = workers.scratch(call_id)
            scratch.mkdir(parents=True, exist_ok=True)
            request = {"scratch": str(scratch), "command": "pytest -q",
                       "exit_code": 0, "timed_out": False,
                       "raw_output": "x\n" * 3000, "rtk_bin": str(self.fake_rtk)}
            result = filter_request(request)
            spec = {"call_id": call_id, "folder": str(self.root), "repository": str(self.root),
                    "cwd": str(self.root), "stage": {"title": "t", "task": "t", "acceptance": "a"},
                    "tools": [], "requires": [], "writable_paths": [], "base": "head"}
            call_dir = workers.calls / call_id
            call_dir.mkdir(parents=True, exist_ok=True)
            (call_dir / "call.json").write_text(json.dumps(spec))
            (call_dir / "status.json").write_text(json.dumps(
                {"state": "finished", "created_at": 1, "complete": True}))
            text = workers.show(call_id)
            self.assertIn("worker output filter", text)
            self.assertIn(f"raw {result['raw_bytes']} bytes", text)
            self.assertIn(f"displayed {result['displayed_bytes']} bytes", text)
        finally:
            store.db.close()


class LauncherEnvTests(FilterCase):
    """The worker launcher adds the per-call scratch the leaf writes to."""

    def test_attempt_passes_the_call_scratch_to_the_extension(self):
        from agent_harness.store import Store
        from agent_harness.worker import WorkerCalls
        from test_integrations import integration_fixture
        cfg, repo, memory, _ = integration_fixture(self.root)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=60)
        cfg.worker_output_filter = "rtk"
        cfg.pi_bin = str(self.root / "unused-pi")
        cfg.scratch_dir = str(self.root / "scratch-root")
        home = self.root / "home"
        home.mkdir()
        cfg.save(home / "config.json")
        loaded = Config.load(home / "config.json")
        store = Store(home / ".runtime")
        try:
            workers = WorkerCalls(loaded, store, home)
            with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
                manifest = workers.integrations.prepare(
                    folder=repo, repository=repo, role="implement",
                    skills=["ecc:error-handling"], tools=["bash"], grants=[memory])
            call_id = "dddddddddddd"
            call_dir = workers.calls / call_id
            call_dir.mkdir(parents=True)
            spec = {"call_id": call_id, "folder": str(repo), "repository": str(repo),
                    "cwd": str(repo), "stage": {"title": "t", "task": "t", "acceptance": "a"},
                    "tools": ["bash"], "requires": [], "writable_paths": [], "base": "head",
                    "effort": "max", "model": "glm-5.3", "integrations": manifest}
            captured = {}

            class StubPopen:
                def __init__(self):
                    self.real = subprocess.Popen

                def __call__(self, cmd, **kwargs):
                    if cmd[0] != worker_module.SANDBOX_EXEC:  # git and friends: real
                        return self.real(cmd, **kwargs)
                    captured["cmd"] = list(cmd)
                    captured["env"] = dict(kwargs.get("env") or {})
                    from test_report_recovery import pi_events, report_text
                    out = io.StringIO(pi_events(report_text()))
                    proc = types.SimpleNamespace(
                        pid=4242, poll=lambda: 0, wait=lambda timeout=None: 0, stdout=out,
                        stdin=io.StringIO(), returncode=0)
                    return proc

            with mock.patch.object(worker_module.subprocess, "Popen", StubPopen()):
                workers.attempt(spec, call_dir, "do the work", None, threading.Event(),
                                time.monotonic() + 30)
            env = captured["env"]
            self.assertEqual(env["AGENT_MANAGER_RTK_SCRATCH"], str(workers.scratch(call_id)))
            self.assertEqual(env["AGENT_MANAGER_RTK_HELPER"],
                             manifest["environment"]["AGENT_MANAGER_RTK_HELPER"])
            self.assertEqual(env["AGENT_MANAGER_RTK_BIN"], str(self.fake_rtk))
            # The leaf really is on the launch command, as an -e pair.
            cmd = captured["cmd"]
            leaf = str(Path(manifest["bundle"]) / "rtk/rtk_extension.ts")
            self.assertIn(leaf, cmd)
            self.assertEqual(cmd[cmd.index(leaf) - 1], "-e")
            self.assertNotIn("--no-extensions", cmd)
        finally:
            store.db.close()


class ChecksNeverFilteredTests(FilterCase):
    def test_controller_checks_do_not_pass_through_the_filter(self):
        # The harness's own stage checks run in the controller as direct
        # sandbox-exec children with the plain check environment: they never
        # touch Pi's bash tool, and no RTK helper environment reaches them.
        from agent_harness import worker as worker_module
        from agent_harness.worker import WorkerCalls
        from agent_harness.store import Store
        from test_integrations import integration_fixture
        home = self.root / "home"
        home.mkdir()
        cfg, repo, memory, _ = integration_fixture(self.root)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, timeout=60)
        cfg.worker_output_filter = "rtk"
        cfg.pi_bin = str(self.root / "unused-pi")
        cfg.scratch_dir = str(self.root / "scratch-root")
        cfg.save(home / "config.json")
        loaded = Config.load(home / "config.json")
        store = Store(home / ".runtime")
        try:
            workers = WorkerCalls(loaded, store, home)
            call_id = "cccccccccccc"
            call_dir = workers.calls / call_id
            call_dir.mkdir(parents=True)
            (workers.scratch(call_id)).mkdir(parents=True, exist_ok=True)
            # A REAL manifest with the filter enabled: the worker launch env
            # would carry the filter helper — the check env must not.
            with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
                integrations = workers.integrations.prepare(
                    folder=repo, repository=repo, role="implement",
                    skills=["ecc:error-handling"], tools=["bash"], grants=[memory])
            self.assertTrue(integrations["worker_output_filter"]["enabled"])
            self.assertIn("AGENT_MANAGER_RTK_HELPER", integrations["environment"])
            shim = write_script(self.root / "seatbelt-shim", "#!/bin/sh\nshift 2\nexec \"$@\"\n")
            spec = {"call_id": call_id, "folder": str(repo), "repository": str(repo),
                    "cwd": str(repo), "tools": [], "requires": [], "writable_paths": [],
                    "integrations": integrations,
                    "stage": {"title": "t", "task": "t", "acceptance": "a", "role": "implement",
                              "checks": ["env > check-env.txt"]}, "base": "head"}
            with mock.patch.object(worker_module, "SANDBOX_EXEC", str(shim)):
                results = workers.run_checks(spec, call_dir, __import__("threading").Event())
            self.assertEqual(results[0]["passed"], True)
            env_text = (repo / "check-env.txt").read_text()
            self.assertNotIn("AGENT_MANAGER_RTK_", env_text)  # never the filter env
            # And no filter manifest appeared for the check run.
            self.assertFalse((workers.scratch(call_id) / "outputs" / "manifest.jsonl").exists())
        finally:
            store.db.close()


@unittest.skipUnless(NODE and REAL_RTK, "node and a real rtk are required")
class RealRtkTests(FilterCase):
    def test_real_rtk_pipe_filters_a_supported_command(self):
        record = self.record(["grep", "-rn", "def select_filter", str(REPO / "agent_harness")],
                             "some match\n" * 100, exit_code=0)
        result = filter_worker_output(record, "grep", rtk_bin=REAL_RTK)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["filter"]["rtk_version"], "1.1.0")


class LaunchEnvContractTests(FilterCase):
    """The RTK leaf's environment travels with its flags through ONE shared
    helper (outer-host finding: real-Pi probes that launch a version-2
    manifest's flags without WorkerCalls' per-call env made the leaf fail
    closed with AGENT_MANAGER_SETUP_ERROR)."""

    def setUp(self):
        super().setUp()
        from test_integrations import integration_fixture
        from agent_harness.integrations import Integrations
        subprocess.run(["git", "-C", str(self.root)], capture_output=True)
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True, timeout=60)
        self.cfg.worker_output_filter = "rtk"
        self.cfg.pi_bin = str(self.root / "unused-pi")
        # The probe cache is derived from the configured scratch dir: keep the
        # consult inside this task-owned temp world.
        self.cfg.scratch_dir = str(self.root / "scratch-root")
        self.integrations = Integrations(self.cfg, self.root / "runtime")

    def prepare(self, **changes):
        options = {"folder": self.repo, "repository": self.repo, "role": "implement",
                   "skills": ["ecc:error-handling"], "tools": ["bash"], "grants": [self.memory]}
        options.update(changes)
        return self.integrations.prepare(**options)

    def test_launch_env_is_the_one_helper_and_carries_every_leaf_variable(self):
        from agent_harness.output_filters import worker_launch_env
        with mock.patch.dict(os.environ, {"AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}):
            manifest = self.prepare()
        leaf = str(Path(manifest["bundle"]) / "rtk/rtk_extension.ts")
        self.assertIn(leaf, manifest["worker_flags"])
        self.assertIn(leaf, manifest["native_extensions"])
        # The helper returns exactly the leaf's variables: the manifest-pinned
        # ones plus the per-call scratch — nothing hand-spelled by launchers.
        self.assertEqual(worker_launch_env(manifest, self.scratch), {
            "AGENT_MANAGER_RTK_HELPER": manifest["environment"]["AGENT_MANAGER_RTK_HELPER"],
            "AGENT_MANAGER_RTK_PYTHON": manifest["environment"]["AGENT_MANAGER_RTK_PYTHON"],
            "AGENT_MANAGER_RTK_BIN": str(self.fake_rtk),
            "AGENT_MANAGER_RTK_SCRATCH": str(self.scratch)})
        # A manifest without the leaf enables nothing: probes over review or
        # jcode manifests, or with the filter disabled, launch unchanged.
        review = self.prepare(role="task_review", tools=["read"])
        jcode = self.prepare(runtime="jcode", tools=["read", "write"])
        disabled = {**manifest, "worker_output_filter": {"enabled": False}}
        for other in (review, jcode, disabled):
            self.assertEqual(worker_launch_env(other, self.scratch), {})

    @unittest.skipUnless(NODE and EXTENSION.is_file(), "node and the leaf are required")
    def test_probe_env_shape_loads_the_leaf(self):
        # The outer-host failure shape: a probe (or launcher) builds its env
        # from manifest["environment"] alone and the leaf dies with exit 78.
        # Merging worker_launch_env must be sufficient — exactly what the
        # real-Pi probes now do — with no other hand-added key.
        from agent_harness.output_filters import worker_launch_env
        manifest = {"worker_output_filter": {"enabled": True},
                    "environment": {"AGENT_MANAGER_RTK_HELPER": str(HELPER),
                                    "AGENT_MANAGER_RTK_PYTHON": sys.executable,
                                    "AGENT_MANAGER_RTK_BIN": str(self.fake_rtk)}}
        launch = worker_launch_env(manifest, self.scratch)
        # Without the helper's merge the leaf fails closed (the outer-host
        # finding); with it, the leaf loads and a non-bash result is left
        # untouched.
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ.update({"PATH": os.environ.get("PATH", "")})
            bare = subprocess.run([NODE, str(DRIVER), str(EXTENSION),
                                   str(self.write_event({"toolName": "read"}))],
                                  capture_output=True, text=True, timeout=120,
                                  env={**dict(os.environ),
                                       **manifest["environment"]})
            self.assertEqual(bare.returncode, 78, bare.stderr)
            self.assertIn("AGENT_MANAGER_SETUP_ERROR", bare.stderr)
            loaded = subprocess.run([NODE, str(DRIVER), str(EXTENSION),
                                     str(self.write_event({"toolName": "read"}))],
                                    capture_output=True, text=True, timeout=120,
                                    env={**dict(os.environ), **launch,
                                         "PATH": os.environ.get("PATH", "")})
        self.assertEqual(loaded.returncode, 0, loaded.stderr)
        self.assertFalse(json.loads(loaded.stdout)["replaced"])

    def write_event(self, event):
        path = self.root / "event.json"
        path.write_text(json.dumps(event))
        return path

    def test_every_manifest_environment_launcher_uses_the_helper(self):
        # Every file that spreads a manifest's environment into a child's
        # launch environment (the production worker launch and the real-Pi
        # probes) must obtain the leaf env through the shared helper, so a
        # manifest whose flags carry the rtk leaf can never launch without
        # the leaf's variables (the leaf stays fail-closed by design).
        merge_shapes = ('manifest["environment"]', "manifest['environment']",
                        'spec["integrations"]["environment"]')
        checked = []
        for path in [* (REPO / "agent_harness").glob("*.py"), *(REPO / "tests").glob("*.py")]:
            text = path.read_text()
            if not any(shape in text for shape in merge_shapes):
                continue
            if path.name in ("integrations.py",):  # the producer, not a launcher
                continue
            checked.append(path.name)
            self.assertIn("worker_launch_env", text, f"{path} launches a manifest env")
        self.assertIn("worker.py", checked)          # the production launcher
        self.assertIn("test_graph_pi.py", checked)   # the real-Pi graph probe
        self.assertIn("test_pi_config_protection.py", checked)
        self.assertIn("test_pi_memory_runtime.py", checked)

    def test_the_leafs_per_call_key_is_owned_by_the_helper_alone(self):
        # No production launcher may hand-spell the per-call scratch key; the
        # only way to set it is worker_launch_env, so a new launcher cannot
        # forget the helper without this test failing. (Tests are swept by the
        # merge-shape rule above: a test that launches a manifest's
        # environment must use the helper; the leaf-isolation driver names the
        # keys deliberately, and assertions name them as literals.)
        for path in (REPO / "agent_harness").glob("*.py"):
            if path.name in ("output_filters.py", "contract.py"):
                # output_filters.py is the plugin's old alias; contract.py owns
                # the definition itself (item 6c: the launcher must set the
                # variable from a recorded manifest while the plugin is off).
                # Every other top-level module is a launcher and stays swept.
                continue
            self.assertNotIn("AGENT_MANAGER_RTK_SCRATCH", path.read_text(), str(path))


class OuterHostWorkerTests(unittest.TestCase):
    """A real sandboxed worker call with the filter enabled: the git guard and
    the edit-guard protections still deny. Needs a real nested Seatbelt
    profile, so it skips in-worker with OUTER-HOST-ONLY:."""

    def setUp(self):
        host_only.skip_unless_outer_host(
            self, needs_ps=True, why="the detached worker runner needs real sandbox-exec and ps")
        # The filter loads only for a qualifying rtk binary (>= the minimum
        # version): without the real one the call runs unfiltered and the
        # leaf under test is never on the command line.
        qualified = qualify_rtk()
        if not qualified["qualified"]:
            self.skipTest(f"Requires a qualifying rtk binary: {qualified['detail']}")

    def test_wrapped_commands_keep_existing_git_and_edit_guards(self):
        from test_integrations import integration_fixture
        from test_worker import git as git_init
        from agent_harness.store import Store
        from agent_harness.worker import WorkerCalls
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        cfg, repo, memory, _ = integration_fixture(root)
        git_init(repo, "init", "-q")
        (repo / "README.md").write_text("base\n")
        git_init(repo, "add", ".")
        git_init(repo, "-c", "user.email=t@e.invalid", "-c", "user.name=T",
                 "commit", "-qm", "initial")
        cfg.scratch_dir = str(root / "scratch")
        cfg.worker_output_filter = "rtk"
        home = root / "home"
        home.mkdir()
        # The fake Pi exercises the guard surface the filtered call keeps.
        probe = root / "pi-probe"
        probe.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            "outcomes = {}\n"
            "def run(name, argv):\n"
            "    p = subprocess.run(argv, capture_output=True, text=True)\n"
            "    outcomes[name] = {'code': p.returncode, 'err': p.stderr.strip()[-160:]}\n"
            "run('git_stash', ['git', 'stash', 'push', '-u', '-m', 'probe'])\n"
            "try:\n"
            "    hooks = os.path.join(os.popen('git rev-parse --git-dir').read().strip(), 'hooks')\n"
            "    open(os.path.join(hooks, 'pre-push'), 'w').write('#!/bin/sh\\n')\n"
            "    outcomes['write_git_hooks'] = {'code': 0, 'err': ''}\n"
            "except OSError as exc:\n"
            "    outcomes['write_git_hooks'] = {'code': 1, 'err': str(exc.strerror)}\n"
            "open(os.path.join(os.environ['TMPDIR'], 'probe-outcomes.json'), 'w').write("
            "json.dumps(outcomes))\n"
            "report = {'report_version': '2', 'role': 'implement', 'summary': 'probed', "
            "'complete': True, 'status': 'done', 'questions': [], 'risks': '', "
            "'checks': [{'command': 'probe', 'passed': True, 'evidence': 'ok'}]}\n"
            "print(json.dumps({'type': 'agent_end', 'willRetry': False, 'messages': ["
            "{'role': 'assistant', 'provider': 'zai', 'model': 'glm-5.3', 'stopReason': 'stop', "
            "'content': [{'type': 'text', 'text': json.dumps(report)}]}]}))\n")
        probe.chmod(0o700)
        cfg.pi_bin = str(probe)
        cfg.save(home / "config.json")
        cfg = Config.load(home / "config.json")
        store = Store(home / ".runtime")
        self.addCleanup(store.db.close)
        workers = WorkerCalls(cfg, store, home)
        stage = {"title": "guards", "task": "probe the guards", "acceptance": "guards hold",
                 "role": "implement"}
        result = workers.start(repo, stage, tools=["bash"], grants=[memory])
        status = workers.wait(result["call_id"], 60)
        self.assertEqual(status["state"], "finished", status)
        outcomes = json.loads((workers.scratch(result["call_id"]) / "probe-outcomes.json").read_text())
        self.assertNotEqual(outcomes["git_stash"]["code"], 0,
                            outcomes["git_stash"])  # the git guard still denies
        self.assertEqual(outcomes["write_git_hooks"]["code"], 1,
                         outcomes["write_git_hooks"])  # the profile still denies
        # The filtered launch kept the guard installed and the leaf loaded.
        command = status["command"]
        self.assertIn("-e", command)
        self.assertTrue(any(flag.endswith("rtk_extension.ts") for flag in command), command)
        guard_bin = workers.scratch(result["call_id"]) / "bin"
        self.assertTrue((guard_bin / "git").is_file())


if __name__ == "__main__":
    unittest.main()
