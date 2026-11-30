"""B3: strict jcode events, streamed activity/trace and session safety.

The unit fixtures are the exact ndjson/stderr shapes B1 captured from the
installed jcode 0.99.1 (tests/fixtures/jcode_ndjson.py, byte-exact): the
multi-turn tool sequence, the torn stream whose `message_end` carries
`stop_reason: null` while the process still exits 0, the SIGTERM-truncated
stream, and the 429/1310 stderr. Launch tests that need a real nested
sandbox-exec skip with the OUTER-HOST-ONLY marker (tests/host_only.py):
inside a worker sandbox they never run and must be reported as checks that
did not run. The real installed-jcode WorkerCalls.start/resume qualification
runs on the outer host once B2's reviewed launch corrections are integrated;
until then it is marked not run in-worker.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import host_only
import jcode_ndjson as jnd
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.jcode import JCODE_WORKER_MODEL, prepare_jcode_home
from agent_harness.providers import CLIProviders, ProviderError
from agent_harness.store import Store
from agent_harness.worker import (WorkerCalls, copy_session_file, copy_stream, jcode_target,
                                  safe_jcode_session_id)
from test_worker import STAGE, FolderTestCase

FAKE_KEY = "zai-fake-key-b3"
REPORT = {"summary": "jcode greeting", "complete": True, "risks": "none",
          "checks": [{"command": "write greeting", "passed": True, "evidence": "hello"}]}

#: One measured-shape multi-tool fake jcode: exact B1 event sequence, a saved
#: session (+ .bak) under the isolated home, and a final fenced JSON report.
FAKE_JCODE_B3 = '''#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, __B3_FIXTURES__)
import jcode_ndjson as jnd
REPORT = ''' + repr(REPORT) + '''
if len(sys.argv) > 1 and sys.argv[1] == "version":
    print(json.dumps({"version": "v0.99.1 (7206efd0c)", "semver": "0.99.1", "base_semver": "0.99.1",
                      "update_semver": "0.99.1", "git_hash": "7206efd0c", "release_build": True}))
    sys.exit(0)
home = os.environ["JCODE_HOME"]
with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
    json.dump({"argv": sys.argv, "cwd": os.getcwd(), "env": dict(os.environ),
               "config": open(os.path.join(home, "config.toml")).read()}, seen)
sessions = os.path.join(home, "sessions")
os.makedirs(sessions, exist_ok=True)
sid = jnd.SESSION_ID
with open(os.path.join(sessions, sid + ".json"), "w") as f:
    f.write(jnd.session_document(sid))
with open(os.path.join(sessions, sid + ".bak"), "w") as f:
    f.write(jnd.session_document(sid))
def emit(text):
    print(text, end="")
emit(jnd.start_event())
emit(jnd.tool_round("call_1", "bash",
                    ['{"command": "echo', ' hi > hi.txt && echo done"}'],
                    "done\\n--- Command finished with exit code: 0 ---\\n"))
emit(jnd.tool_round("call_2", "read",
                    ['{"file_path": "hi.txt",', ' "intent": "read it back"}'],
                    "    1\\thi\\n"))
emit(jnd.turn(["```json\\n", json.dumps(REPORT), "\\n```\\n"]))
emit(jnd.done_event("```json\\n" + json.dumps(REPORT) + "\\n```\\n"))
'''

#: A torn run: the start event and one text delta, then exit 0 with no final
#: message_end and no done (the SIGTERM shape, B1 p16) — the session file is
#: already saved, so the recorded session id keeps the call resumable.
FAKE_JCODE_TORN = '''#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, __B3_FIXTURES__)
import jcode_ndjson as jnd
if len(sys.argv) > 1 and sys.argv[1] == "version":
    print(json.dumps({"version": "v0.99.1 (7206efd0c)", "semver": "0.99.1", "base_semver": "0.99.1",
                      "update_semver": "0.99.1", "git_hash": "7206efd0c", "release_build": True}))
    sys.exit(0)
sessions = os.path.join(os.environ["JCODE_HOME"], "sessions")
os.makedirs(sessions, exist_ok=True)
sid = jnd.SESSION_ID
with open(os.path.join(sessions, sid + ".json"), "w") as f:
    f.write(jnd.session_document(sid))
print(jnd.start_event(), end="")
print(json.dumps({"text": "partial answer that never completes", "type": "text_delta"}))
'''


class JcodeAnswerStrictTests(unittest.TestCase):
    """The measured event contract of CLIProviders.jcode_answer (B1 §1/§5)."""

    def parse(self, raw, err="", returncode=0, timezone="Asia/Shanghai"):
        return CLIProviders.jcode_answer(raw, err, returncode, timezone=timezone)

    def test_measured_baseline_answers_the_last_turn(self):
        self.assertEqual(self.parse(jnd.P01_BASELINE), "created hello.txt")

    def test_measured_multi_tool_sequence_answers_the_final_turn(self):
        self.assertEqual(self.parse(jnd.P02_MULTI_TOOL), "all tools done")

    def test_one_enclosing_json_fence_is_normalised(self):
        report = json.dumps({"summary": "s", "complete": True, "risks": "r", "checks": []})
        fenced = "```json\n" + report + "\n```\n"
        raw = jnd.start_event() + jnd.turn([fenced]) + jnd.done_event(fenced)
        self.assertEqual(self.parse(raw), report)

    def test_arbitrary_turn_prelude_never_leaks_into_the_answer(self):
        decoy = json.dumps({"summary": "prelude", "complete": True, "risks": "r", "checks": []})
        raw = (jnd.start_event()
               + jnd.turn(["```json\n" + decoy + "\n```\n"])         # turn 1: fenced, success-looking
               + jnd.tool_round("call_1", "bash", ["true"], "ok\n")  # a tool round between turns
               + jnd.turn(["intermediate prose"])                    # turn 2: plain text
               + jnd.tool_round("call_2", "read", ['{"file_path": "x"}'], "1 x\n")
               + jnd.turn(["final answer"])                          # turn 3: the answer
               + jnd.done_event("final answer"))
        self.assertEqual(self.parse(raw), "final answer")

    def test_torn_stream_with_null_stop_never_succeeds_on_exit_zero(self):
        with self.assertRaises(ProviderError) as caught:
            self.parse(jnd.P15_TORN)  # exit 0, done.text carries the partial answer
        self.assertTrue(caught.exception.transient, str(caught.exception))
        self.assertFalse(caught.exception.exhausted)
        self.assertIn("stop_reason", str(caught.exception))

    def test_sigterm_shape_without_final_message_end_is_transient(self):
        with self.assertRaises(ProviderError) as caught:
            self.parse(jnd.P16_SIGTERM)
        self.assertTrue(caught.exception.transient)

    def test_explicit_completion_accepts_zero_usage_metadata(self):
        report = '{"complete": true}'
        raw = (jnd.start_event() + jnd.turn([report])
               + jnd.done_event(report, input_tokens=0, output_tokens=0))
        self.assertEqual(self.parse(raw), report)

    def test_wrong_provider_fails_hard(self):
        raw = jnd.variant(jnd.P01_BASELINE, **{"start": {"provider": "zai"}})
        with self.assertRaises(ProviderError) as caught:
            self.parse(raw)
        self.assertFalse(caught.exception.transient)
        self.assertIn("zai-harness", str(caught.exception))

    def test_wrong_model_fails_hard(self):
        raw = jnd.variant(jnd.P01_BASELINE, **{"start": {"model": "glm-5.3"}})
        with self.assertRaises(ProviderError) as caught:
            self.parse(raw)
        self.assertFalse(caught.exception.transient)
        self.assertIn(JCODE_WORKER_MODEL, str(caught.exception))

    def test_a_later_start_cannot_hide_a_different_model(self):
        wrong = json.dumps({"type": "start", "provider": "zai-harness", "model": "different-model"})
        with self.assertRaises(ProviderError):
            self.parse(wrong + "\n" + jnd.P01_BASELINE)

    def test_missing_identity_in_start_fails_hard(self):
        raw = jnd.variant(jnd.P01_BASELINE, **{"start": {"provider": None, "model": None}})
        with self.assertRaises(ProviderError) as caught:
            self.parse(raw)
        self.assertFalse(caught.exception.transient)

    def test_done_event_identity_mismatch_fails(self):
        raw = jnd.variant(jnd.P01_BASELINE, **{"done": {"model": "glm-5.3"}})
        with self.assertRaises(ProviderError) as caught:
            self.parse(raw)
        self.assertIn("done", str(caught.exception))

    def test_exit_nonzero_classifies_the_429_body_from_stderr_only(self):
        # A full success-shaped event stream must not soften the exit-code
        # verdict, and the classification reads stderr only.
        with self.assertRaises(ProviderError) as caught:
            self.parse(jnd.P01_BASELINE, jnd.ERROR_429, 1)
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(caught.exception.reset_at, 1793462400)  # 2026-11-01 00:00:00 +08:00

    def test_assistant_text_discussing_quotas_is_never_an_error(self):
        talk = ("The Z.ai account hit its weekly rate limit: quota exhausted, "
                "too many requests, usage limit will reset at 2026-11-01 00:00:00.")
        raw = jnd.variant(jnd.P01_BASELINE,
                          **{"text_delta": {"text": talk}, "done": {"text": talk, "usage": None}})
        self.assertEqual(self.parse(raw), talk)

    def test_exit_nonzero_without_stderr_stays_hard_and_signaled_is_transient(self):
        with self.assertRaises(ProviderError) as crashed:
            self.parse(jnd.P01_BASELINE, "", 1)
        self.assertFalse(crashed.exception.transient)
        with self.assertRaises(ProviderError) as killed:
            self.parse(jnd.P16_SIGTERM, "", -15)
        self.assertTrue(killed.exception.transient)

    def test_no_output_at_all_is_transient(self):
        with self.assertRaises(ProviderError) as caught:
            self.parse("", "", 0)
        self.assertTrue(caught.exception.transient)
        self.assertIn("start", str(caught.exception))

    def test_torn_line_in_the_middle_is_rejected(self):
        lines = jnd.P01_BASELINE.splitlines(True)
        torn = lines[:8] + ['{"text": "tor'] + lines[8:]
        with self.assertRaises(ProviderError) as caught:
            self.parse("".join(torn))
        self.assertIn("Unreadable jcode output at line 9", str(caught.exception))

    def test_torn_trailing_line_after_done_is_tolerated(self):
        raw = jnd.P01_BASELINE + '{"text": "trailing garbage'
        self.assertEqual(self.parse(raw), "created hello.txt")

    def test_empty_final_answer_fails(self):
        raw = (jnd.start_event() + jnd.tool_round("call_1", "bash", ["true"], "ok\n")
               + json.dumps({"stop_reason": "stop", "type": "message_end"}) + "\n"
               + jnd.done_event(""))
        with self.assertRaises(ProviderError) as caught:
            self.parse(raw)
        self.assertIn("empty", str(caught.exception))

    def test_text_after_the_final_message_end_is_transient(self):
        raw = (jnd.start_event() + jnd.turn(["done talking"])
               + json.dumps({"text": "more?", "type": "text_delta"}) + "\n"
               + jnd.done_event("done talking"))
        with self.assertRaises(ProviderError) as caught:
            self.parse(raw)
        self.assertTrue(caught.exception.transient)


class JcodeStreamTests(unittest.TestCase):
    def test_controller_session_recorder_records_into_the_call_directory(self):
        controller = object.__new__(WorkerCalls)
        recorded = []
        controller.write_status = lambda directory, **fields: recorded.append((directory, fields))
        directory = Path("call-directory")
        controller.session_recorder(directory)("session_safe")
        self.assertEqual(recorded, [(directory, {"session_id": "session_safe"})])
    """copy_stream: retention, live activity and early session recording."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.activity = self.root / "activity.json"
        self.log = self.root / "stdout.log"

    def tearDown(self):
        self.tmp.cleanup()

    def read_activity(self):
        try:
            return json.loads(self.activity.read_text())
        except (OSError, ValueError):
            return None

    def pump(self, lines, sessions):
        """Run copy_stream over `lines`, returning the activity state observed
        after each line was processed (the generator reads the file between
        yields) plus the retained log text."""
        observed = []

        def generate():
            for index, line in enumerate(lines):
                if index:
                    observed.append(self.read_activity())
                yield line

        with self.log.open("w") as out:
            copy_stream(generate(), out, self.activity, sessions.append)
        observed.append(self.read_activity())
        return observed, self.log.read_text()

    def running(self, snapshot, ident):
        if not snapshot:
            return None
        return next((tool for tool in snapshot["running"] if tool["id"] == ident), None)

    def test_measured_sequence_keeps_every_event_exactly_once(self):
        observed, retained = self.pump(jnd.P02_MULTI_TOOL.splitlines(True), [])
        self.assertEqual(retained, jnd.P02_MULTI_TOOL)
        self.assertEqual(observed[-1]["running"], [])
        # No re-sent snapshots in jcode's ndjson: 500 deltas stay 500 lines.
        many = "".join(json.dumps({"text": "x" * 40, "type": "text_delta"}) + "\n"
                       for _ in range(500))
        raw = jnd.start_event() + many + jnd.turn(["end"]) + jnd.done_event("end")
        _, retained = self.pump(raw.splitlines(True), [])
        self.assertEqual(retained.count('"type": "text_delta"'), 501)
        self.assertEqual(len(retained), len(raw))

    def test_session_id_is_recorded_from_start_immediately(self):
        sessions = []
        raw = jnd.start_event() + jnd.turn(["hello"]) + jnd.done_event("hello")
        observed, _ = self.pump(raw.splitlines(True), sessions)
        self.assertEqual(sessions, [jnd.SESSION_ID])
        self.assertIsNotNone(observed[0])  # recorded before anything else ran

    def test_second_start_event_does_not_re_record(self):
        sessions = []
        raw = (jnd.start_event() + jnd.turn(["a"]) + jnd.done_event("a")
               + jnd.start_event() + jnd.turn(["b"]) + jnd.done_event("b"))
        self.pump(raw.splitlines(True), sessions)
        self.assertEqual(sessions, [jnd.SESSION_ID])

    def test_tool_lifecycle_with_input_reconstruction_by_tool_id(self):
        args = ['{"command": "echo', ' hi && echo done"}']
        raw = (jnd.start_event() + jnd.tool_round("call_1", "bash", args, "done\n")
               + jnd.turn(["ok"]) + jnd.done_event("ok"))
        observed, _ = self.pump(raw.splitlines(True), [])
        # Lines: start, tool_start, input, input, tool_exec, message_end,
        # tokens, tool_done, text_delta, message_end, done.
        self.assertIsNone(self.running(observed[0], "call_1"))      # after the start event
        fresh = self.running(observed[1], "call_1")                 # after tool_start
        self.assertEqual((fresh["tool"], fresh["target"]), ("bash", ""))
        partial = self.running(observed[2], "call_1")               # after the first tool_input
        self.assertEqual(partial["target"], '{"command": "echo')
        complete = self.running(observed[3], "call_1")              # after the second tool_input
        self.assertEqual(complete["target"], "echo hi && echo done")
        self.assertEqual(self.running(observed[4], "call_1")["target"],
                         "echo hi && echo done")                    # tool_exec: still running
        for later in observed[5:7]:                                 # message_end/tokens keep it
            self.assertIsNotNone(self.running(later, "call_1"))
        self.assertIsNone(self.running(observed[7], "call_1"))      # after tool_done
        self.assertEqual(observed[-1]["running"], [])
        self.assertIsInstance(observed[-1]["last_output_at"], float)

    def test_unparseable_line_is_retained_without_breaking_the_stream(self):
        raw = jnd.start_event() + "not json at all\n" + jnd.turn(["a"]) + jnd.done_event("a")
        _, retained = self.pump(raw.splitlines(True), [])
        self.assertEqual(retained, raw)

    def test_jcode_target_reconstructs_partial_and_complete_args(self):
        self.assertEqual(jcode_target('{"command": "echo hi"}'), "echo hi")
        self.assertEqual(jcode_target('{"command": "echo'), '{"command": "echo')
        self.assertEqual(jcode_target("[1, 2]"), "[1, 2]")

    def test_safe_session_id_rule(self):
        self.assertEqual(safe_jcode_session_id(jnd.SESSION_ID), jnd.SESSION_ID)
        self.assertEqual(safe_jcode_session_id("session_kitten_1793182816994_a7269d41bb1f60d4"),
                         "session_kitten_1793182816994_a7269d41bb1f60d4")
        for bad in ("../evil", "a/b", "a\\b", "", ".", "..", ".hidden", "x" * 200, None, 5, []):
            self.assertIsNone(safe_jcode_session_id(bad), repr(bad))


class JcodeControllerTestCase(FolderTestCase):
    """A repository, a harness home and a configured controller (no worker CLI)."""

    def setUp(self):
        super().setUp()
        # A controller inside a jcode session carries JCODE_* switches; the
        # runtime refuses those, so scrub them as an interactive one has none.
        self._inherited_jcode = {key: value for key, value in os.environ.items() if key.startswith("JCODE_")}
        for key in self._inherited_jcode:
            os.environ.pop(key, None)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        for path in (self.home, self.bin):
            path.mkdir()
        self.key_file = self.root / "zai.env"
        self.key_file.write_text("# jcode env\nZHIPU_API_KEY='" + FAKE_KEY + "'\n")
        self.store = Store(self.home / ".runtime")
        self.configure()

    def configure(self, **jcode):
        section = {"bin": str(self.bin / "jcode"), "env_file": str(self.key_file),
                   "api_key_env": "ZHIPU_API_KEY",
                   "base_url": "https://api.z.ai/api/coding/paas/v4", **jcode}
        Config(profile="manager", pi_bin=str(self.bin / "pi"), scratch_dir=str(self.root / "scratch"),
               jcode=section, worker_resume_delays=[]).save(self.home / "config.json")
        self.cfg = Config.load(self.home / "config.json")
        self.workers = WorkerCalls(self.cfg, self.store, self.home)

    def tearDown(self):
        self.store.db.close()
        os.environ.update(self._inherited_jcode)
        super().tearDown()

    def register_call(self, call_id, runtime="jcode", sid=None, session_files=("json", "bak"),
                      extra_sessions=(), state="finished"):
        """A recorded call with a per-call JCODE_HOME and optional sessions."""
        call_dir = self.workers.calls / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        spec = {"call_id": call_id, "folder": str(self.repo), "repository": str(self.repo),
                "cwd": str(self.repo), "stage": STAGE, "tools": ["read"], "requires": [],
                "writable_paths": [], "model": "glm-5.3", "effort": "max", "base": "deadbeef",
                "created_at": time.time(), "resume": None, "worker_runtime": runtime}
        (call_dir / "call.json").write_text(json.dumps(spec))
        status = {"state": state}
        if sid is not None:
            status["session_id"] = sid
        (call_dir / "status.json").write_text(json.dumps(status))
        sessions = self.workers.session_dir(call_id)
        sessions.mkdir(parents=True, exist_ok=True)
        for name in session_files:
            if name == "json":
                (sessions / f"{sid}.json").write_text(jnd.session_document(sid))
            elif name == "bak":
                (sessions / f"{sid}.bak").write_text(jnd.session_document(sid))
        for name in extra_sessions:
            (sessions / name).write_text(jnd.session_document("session_other_1"))
        return call_dir

    def new_call_spec(self, call_id):
        """A fresh jcode call spec whose isolated home exists, as start() makes."""
        home, _ = prepare_jcode_home(self.workers.scratch(call_id), self.cfg.jcode)
        return {"call_id": call_id, "worker_runtime": "jcode", "jcode": {"home": str(home)}}


class JcodeTraceTests(JcodeControllerTestCase):
    """trace(): jcode tool_start/tool_input/tool_exec/tool_done, Pi unchanged."""

    def traced(self, call_id, log_text, limit=10, state="running", activity=None):
        call_dir = self.workers.calls / call_id
        call_dir.mkdir(parents=True, exist_ok=True)
        (call_dir / "stdout.log").write_text(log_text)
        status = {"state": state}
        if activity is not None:
            (call_dir / "activity.json").write_text(json.dumps(activity))
            status["state"] = "running"
        (call_dir / "status.json").write_text(json.dumps(status))
        return self.workers.trace(call_dir, limit)

    def test_measured_multi_tool_sequence_traces_with_reconstructed_input(self):
        lines = self.traced("aaaaaaaaaaaa", jnd.P02_MULTI_TOOL, state="finished")
        self.assertEqual(len(lines), 4)
        self.assertIn("- write: ", lines[0])
        self.assertIn('"file_path": "t.txt"', lines[0])
        self.assertIn("Created t.txt (1 lines): 1+ alpha beta gamma", lines[0])
        self.assertIn("- read: ", lines[1])
        self.assertIn("1 alpha beta gamma", lines[1])
        self.assertIn("- edit: ", lines[2])
        self.assertIn("replaced 1 occurrence(s)", lines[2])
        self.assertIn("- agentgrep: ", lines[3])
        self.assertIn("ERROR ", lines[3])
        self.assertIn("requires 'query'", lines[3])

    def test_split_input_deltas_reconstruct_one_target(self):
        args = ['{"command": "echo', ' hi && echo done"}']
        raw = jnd.start_event() + jnd.tool_round("call_1", "bash", args, "done\n")
        lines = self.traced("bbbbbbbbbbbb", raw, state="finished")
        self.assertEqual(lines, ["- bash: echo hi && echo done -> done"])

    def test_unfinished_tool_is_running_while_active_and_unfinished_after(self):
        raw = "\n".join([jnd.start_event().strip(),
                         json.dumps({"id": "call_1", "name": "bash", "type": "tool_start"}),
                         json.dumps({"delta": '{"command": "sleep 1000"}', "type": "tool_input"}),
                         json.dumps({"id": "call_1", "name": "bash", "type": "tool_exec"})]) + "\n"
        started = time.time() - 30
        activity = {"running": [{"id": "call_1", "tool": "bash", "target": "sleep 1000",
                                 "started_at": started}], "last_output_at": started}
        lines = self.traced("cccccccccccc", raw, activity=activity)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("- bash: sleep 1000 -> (running "), lines[0])
        lines = self.traced("dddddddddddd", raw, state="failed")
        self.assertEqual(lines, ["- bash: sleep 1000 -> (unfinished)"])

    def test_pi_events_still_pair_by_toolCallId(self):
        pi = "\n".join([
            json.dumps({"type": "tool_execution_start", "toolCallId": "t1", "toolName": "bash",
                        "args": {"command": "echo hi"}}),
            json.dumps({"type": "tool_execution_end", "toolCallId": "t1", "toolName": "bash",
                        "isError": False,
                        "result": {"content": [{"type": "text", "text": "hi\n"}]}})]) + "\n"
        lines = self.traced("eeeeeeeeeeee", pi, state="finished")
        self.assertEqual(lines, ["- bash: echo hi -> hi"])


class JcodeSessionTests(JcodeControllerTestCase):
    """session_file resolution and the resume copy, against untrusted output."""

    def test_session_file_resolves_the_recorded_session_id(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID)
        path = self.workers.session_file("aaaaaaaaaaaa")
        self.assertEqual(path, self.workers.session_dir("aaaaaaaaaaaa") / f"{jnd.SESSION_ID}.json")
        self.assertEqual(path.parent.parent, self.workers.scratch("aaaaaaaaaaaa") / "jcode-home")
        self.assertTrue(path.is_file())

    def test_session_without_a_recorded_id_is_none(self):
        self.register_call("aaaaaaaaaaaa", sid=None)
        self.assertIsNone(self.workers.session_file("aaaaaaaaaaaa"))

    def test_unsafe_recorded_session_ids_are_refused(self):
        for bad in ("../evil", "a/b", "", ".hidden", "x" * 200):
            self.register_call("aaaaaaaaaaaa", sid=bad, session_files=())
            with self.assertRaises(ValueError, msg=repr(bad)) as caught:
                self.workers.session_file("aaaaaaaaaaaa")
            self.assertIn("Unsafe jcode session id", str(caught.exception))
            (self.workers.calls / "aaaaaaaaaaaa" / "status.json").unlink()

    def test_symlinked_home_sessions_or_file_are_refused(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID, session_files=())
        home = self.workers.scratch("aaaaaaaaaaaa") / "jcode-home"
        sessions = home / "sessions"
        outside = self.root / "outside-session.json"
        outside.write_text(jnd.session_document())
        # A session file replaced by a symlink to a host file.
        (sessions / f"{jnd.SESSION_ID}.json").symlink_to(outside)
        with self.assertRaises(ValueError) as caught:
            self.workers.session_file("aaaaaaaaaaaa")
        self.assertIn("symlink", str(caught.exception))
        (sessions / f"{jnd.SESSION_ID}.json").unlink()
        # The whole sessions directory replaced by a symlink.
        sessions.rmdir()
        (self.root / "outside-dir").mkdir()
        sessions.symlink_to(self.root / "outside-dir", target_is_directory=True)
        with self.assertRaises(ValueError):
            self.workers.session_file("aaaaaaaaaaaa")
        sessions.unlink()
        # The per-call home itself replaced by a symlink.
        home.rmdir()
        home.symlink_to(self.root / "outside-dir", target_is_directory=True)
        with self.assertRaises(ValueError):
            self.workers.session_file("aaaaaaaaaaaa")

    def test_call_directory_symlink_escape_is_refused(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID)
        scratch = self.workers.scratch("aaaaaaaaaaaa")
        tampered = self.workers.scratch_root / "tampered-call"
        tampered.mkdir()
        shutil.move(str(scratch), str(tampered))
        scratch.symlink_to(tampered / "aaaaaaaaaaaa", target_is_directory=True)
        with self.assertRaises(ValueError) as caught:
            self.workers.session_file("aaaaaaaaaaaa")
        self.assertIn("escapes", str(caught.exception))

    def test_pi_sessions_stay_in_the_pi_session_dir(self):
        # Sessions never move between runtimes: a Pi call's conversation is
        # its .jsonl under scratch/session, never the jcode home.
        self.register_call("aaaaaaaaaaaa", runtime="pi", sid=None)
        pi_sessions = self.workers.scratch("aaaaaaaaaaaa") / "session"
        pi_sessions.mkdir(parents=True, exist_ok=True)
        (pi_sessions / "pi-session.jsonl").write_text("{}\n")
        self.assertEqual(self.workers.session_file("aaaaaaaaaaaa"), pi_sessions / "pi-session.jsonl")
        # A jcode call's home beside it changes nothing for the Pi call.
        self.register_call("bbbbbbbbbbbb", sid=jnd.SESSION_ID)
        self.assertEqual(self.workers.session_file("aaaaaaaaaaaa"), pi_sessions / "pi-session.jsonl")

    def test_resume_refuses_to_switch_runtimes(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID)
        with self.assertRaises(ValueError) as caught:
            self.workers.resume("aaaaaaaaaaaa", "again", runtime="pi")
        self.assertIn("not portable", str(caught.exception))

    def test_copy_jcode_session_copies_exactly_that_session_and_bak(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID,
                           extra_sessions=["session_other_1.json"])
        spec = self.new_call_spec("bbbbbbbbbbbb")
        sid = self.workers.copy_jcode_session(
            spec, {"from": "aaaaaaaaaaaa",
                   "session": str(self.workers.session_file("aaaaaaaaaaaa"))})
        self.assertEqual(sid, jnd.SESSION_ID)
        source = self.workers.session_dir("aaaaaaaaaaaa")
        destination = Path(spec["jcode"]["home"]) / "sessions"
        self.assertEqual(sorted(path.name for path in destination.iterdir()),
                         [f"{jnd.SESSION_ID}.bak", f"{jnd.SESSION_ID}.json"])
        self.assertEqual((destination / f"{sid}.json").read_text(),
                         (source / f"{sid}.json").read_text())
        self.assertEqual((destination / f"{sid}.bak").read_text(),
                         (source / f"{sid}.bak").read_text())
        # The old home keeps everything; the new home keeps its pinned config.
        self.assertTrue((source / "session_other_1.json").is_file())
        config = destination.parent / "config.toml"
        self.assertTrue(config.is_file())
        self.assertNotIn(FAKE_KEY, config.read_text())

    def test_copy_works_without_a_bak_sibling(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID, session_files=("json",))
        spec = self.new_call_spec("bbbbbbbbbbbb")
        self.workers.copy_jcode_session(spec, {"from": "aaaaaaaaaaaa",
                                               "session": str(self.workers.session_file("aaaaaaaaaaaa"))})
        destination = Path(spec["jcode"]["home"]) / "sessions"
        self.assertEqual([path.name for path in destination.iterdir()],
                         [f"{jnd.SESSION_ID}.json"])

    def test_copy_refuses_a_symlinked_destination_home_before_writing(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID)
        spec = self.new_call_spec("bbbbbbbbbbbb")
        home = Path(spec["jcode"]["home"])
        shutil.rmtree(home)
        outside = self.root / "outside-home"
        outside.mkdir()
        home.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ProviderError):
            self.workers.copy_jcode_session(
                spec, {"from": "aaaaaaaaaaaa",
                       "session": str(self.workers.session_file("aaaaaaaaaaaa"))})
        self.assertEqual(list(outside.iterdir()), [])

    def test_copy_of_a_missing_session_fails_clearly_and_hard(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID, session_files=())
        spec = self.new_call_spec("bbbbbbbbbbbb")
        with self.assertRaises(ProviderError) as caught:
            self.workers.copy_jcode_session(
                spec, {"from": "aaaaaaaaaaaa",
                       "session": str(self.workers.session_dir("aaaaaaaaaaaa") / f"{jnd.SESSION_ID}.json")})
        self.assertFalse(caught.exception.transient)
        self.assertIn(jnd.SESSION_ID, str(caught.exception))

    def test_copy_refuses_an_unsafe_recorded_session(self):
        spec = self.new_call_spec("bbbbbbbbbbbb")
        for recorded in (str(self.root / "bad name.json"),          # a space: no safe id
                         str(self.root / ("x" * 200 + ".json"))):   # overlong id
            with self.assertRaises(ProviderError, msg=recorded):
                self.workers.copy_jcode_session(spec, {"from": "aaaaaaaaaaaa", "session": recorded})

    def test_copy_never_follows_a_symlinked_source_or_destination(self):
        self.register_call("aaaaaaaaaaaa", sid=jnd.SESSION_ID, session_files=())
        secret = self.root / "private.txt"
        secret.write_text("host secret\n")
        sessions = self.workers.session_dir("aaaaaaaaaaaa")
        (sessions / f"{jnd.SESSION_ID}.json").symlink_to(secret)
        spec = self.new_call_spec("bbbbbbbbbbbb")
        with self.assertRaises(ProviderError) as caught:
            self.workers.copy_jcode_session(
                spec, {"from": "aaaaaaaaaaaa",
                       "session": str(sessions / f"{jnd.SESSION_ID}.json")})
        self.assertIn("symlink", str(caught.exception))
        self.assertEqual(secret.read_text(), "host secret\n")
        destination = Path(spec["jcode"]["home"]) / "sessions"
        self.assertTrue(not destination.exists() or list(destination.iterdir()) == [])
        # A symlinked destination sessions directory is refused too.
        (sessions / f"{jnd.SESSION_ID}.json").unlink()
        (sessions / f"{jnd.SESSION_ID}.json").write_text(jnd.session_document())
        victim = Path(spec["jcode"]["home"]) / "sessions"
        victim.mkdir(parents=True, exist_ok=True)
        victim.rmdir()
        (self.root / "outside-dir").mkdir()
        victim.symlink_to(self.root / "outside-dir", target_is_directory=True)
        with self.assertRaises(ProviderError):
            self.workers.copy_jcode_session(
                spec, {"from": "aaaaaaaaaaaa",
                       "session": str(sessions / f"{jnd.SESSION_ID}.json")})

    def test_copy_session_file_refuses_non_regular_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "sessions", Path(tmp) / "t.json"
            source.mkdir()
            with self.assertRaises(ValueError):
                copy_session_file(source, target)
            self.assertFalse(target.exists())


class JcodeFakeEndToEndTests(JcodeControllerTestCase):
    """The streamed activity/session contract through real launches of a fake
    jcode that emits the exact measured event sequences. The detached runner
    needs a real nested sandbox-exec profile, so this never runs inside a
    worker sandbox (AM-010); the manager runs it on the outer host."""

    def setUp(self):
        super().setUp()
        host_only.skip_unless_outer_host(
            self, why="a real nested sandbox-exec launch of the fake jcode worker")
        self.fake = self.bin / "jcode"
        self.write_fake(FAKE_JCODE_B3)

    def write_fake(self, script):
        fixtures = str(Path(__file__).resolve().parent / "fixtures")
        self.fake.write_text(script.replace("__B3_FIXTURES__", repr(fixtures)))
        self.fake.chmod(0o700)
        self.configure(bin=str(self.fake))

    def settled(self, call_id, timeout=60):
        status = self.workers.wait(call_id, timeout)
        self.assertNotIn(status["state"], ("starting", "running"), status)
        return status

    def seen(self, call_id):
        return json.loads((self.workers.scratch(call_id) / "tmp" / "seen.json").read_text())

    def test_finished_run_records_the_session_and_streams_the_tools(self):
        started = self.workers.start(self.repo, STAGE, tools=["read", "bash"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        status = self.settled(started["call_id"])
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertTrue(status["complete"])
        # The session id is recorded from the start event, and resolves inside
        # the call's own isolated home.
        self.assertEqual(status["session_id"], jnd.SESSION_ID)
        session = self.workers.session_file(started["call_id"])
        self.assertEqual(session, self.workers.session_dir(started["call_id"]) / f"{jnd.SESSION_ID}.json")
        self.assertTrue(session.is_file())
        # The streamed trace shows the multi-turn tool sequence.
        call_dir = self.workers.calls / started["call_id"]
        trace = self.workers.trace(call_dir, 10)
        self.assertTrue(any(line.startswith("- bash: echo hi > hi.txt") for line in trace), trace)
        self.assertTrue(any(line.startswith("- read: ") for line in trace), trace)
        # Every jcode event is retained exactly once.
        log = (call_dir / "stdout.log").read_text()
        self.assertEqual(log.count('"type": "start"'), 1)
        self.assertEqual(log.count('"type": "done"'), 1)

    def test_torn_run_records_the_session_even_though_it_fails(self):
        self.write_fake(FAKE_JCODE_TORN)
        started = self.workers.start(self.repo, STAGE, tools=["read"], runtime="jcode")
        status = self.settled(started["call_id"])
        self.assertEqual(status["state"], "failed", status)
        self.assertEqual(status["failure"]["kind"], "transient", status["failure"])
        self.assertIn("stop_reason", status["failure"]["message"])
        # Partial failure keeps the session on record: resume stays possible.
        self.assertEqual(status["session_id"], jnd.SESSION_ID)
        self.assertTrue(self.workers.session_file(started["call_id"]).is_file())

    def test_resume_copies_the_session_and_bak_into_the_new_home(self):
        self.write_fake(FAKE_JCODE_B3)
        first = self.workers.start(self.repo, STAGE, tools=["read"], runtime="jcode")
        self.assertEqual(self.settled(first["call_id"])["state"], "finished")
        resumed = self.workers.resume(first["call_id"], "Continue")
        self.assertEqual(resumed["status"], "started", resumed)
        self.assertEqual(resumed["runtime"], "jcode")
        status = self.settled(resumed["call_id"])
        self.assertEqual(status["state"], "finished", status.get("failure"))
        argv = self.seen(resumed["call_id"])["argv"]
        self.assertIn("--resume", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], jnd.SESSION_ID)
        destination = self.workers.session_dir(resumed["call_id"])
        self.assertEqual(sorted(path.name for path in destination.iterdir()),
                         [f"{jnd.SESSION_ID}.bak", f"{jnd.SESSION_ID}.json"])


class RealJcodeQualificationTests(JcodeControllerTestCase):
    """WorkerCalls.start/resume with the real installed jcode against the
    offline fake OpenAI server (tests/fixtures/jcode_fake_openai.py): no Z.ai
    call and a dummy key file only. Final actual-launch qualification runs on
    the outer host after B2's reviewed launch corrections are integrated;
    inside a worker this class is not run and must be reported as such."""

    REAL_BIN = (Path.home() / '.jcode/builds/versions/0.99.1/jcode')

    def setUp(self):
        super().setUp()
        host_only.skip_unless_outer_host(
            self, why="real installed jcode needs a real nested sandbox-exec launch")
        if not (self.REAL_BIN.is_file() and os.access(self.REAL_BIN, os.X_OK)):
            self.skipTest(f"installed jcode not found: {self.REAL_BIN}")
        import jcode_fake_openai as fake_server
        self.report = json.dumps({"summary": "real jcode run", "complete": True, "risks": "none",
                                  "checks": [{"command": "bash echo", "passed": True,
                                              "evidence": "hello.txt"}]})
        script = [{"tool": "bash", "args": {"command": "echo netdenied > hello.txt"}},
                  {"text": self.report}]
        self.server, self.port = fake_server.serve(0, str(self.root / "requests.ndjson"), script)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.configure(bin=str(self.REAL_BIN), base_url=f"http://127.0.0.1:{self.port}/v1")

    def test_start_and_resume_with_the_installed_jcode(self):
        started = self.workers.start(self.repo, STAGE, tools=["read", "bash"], runtime="jcode")
        self.assertEqual(started["status"], "started", started)
        status = self.workers.wait(started["call_id"], 180)
        self.assertEqual(status["state"], "finished", status.get("failure"))
        self.assertTrue(status["complete"], status.get("report"))
        self.assertEqual((self.repo / "hello.txt").read_text().strip(), "netdenied")
        sid = status["session_id"]
        self.assertTrue(safe_jcode_session_id(sid), sid)
        self.assertTrue(self.workers.session_file(started["call_id"]).is_file())
        resumed = self.workers.resume(started["call_id"], "Continue")
        self.assertEqual(resumed["status"], "started", resumed)
        again = self.workers.wait(resumed["call_id"], 180)
        self.assertEqual(again["state"], "finished", again.get("failure"))
        destination = self.workers.session_dir(resumed["call_id"])
        self.assertTrue((destination / f"{sid}.json").is_file())
        # The fake server saw the resumed history, never a Z.ai endpoint.
        requests = [json.loads(line) for line in (self.root / "requests.ndjson").read_text().splitlines()]
        posts = [r for r in requests if r["method"] == "POST"]
        self.assertGreaterEqual(len(posts), 3)
        self.assertTrue(all(r["path"].endswith("/chat/completions") for r in posts))


if __name__ == "__main__":
    unittest.main()
