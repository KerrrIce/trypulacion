"""B5: doctor's optional-jcode reporting and the offline sandbox probe.

Plain `doctor` is metadata-only (the configured key file is stat'ed, never
read); an unavailable optional jcode never breaks an unchanged Pi-only
profile, while a *selected* jcode reports actionable problems. The offline
probe is exercised end to end against a scripted local server with a fake
jcode binary and the dummy key only — no real key file is ever opened and no
model endpoint is contacted. Real-seatbelt runs (fake and installed jcode)
are OUTER-HOST-ONLY: nested `sandbox-exec` is impossible inside a worker
sandbox (AM-010), so those checks are reported `passed: false` / "not run:
needs outer host" by workers and verified by the manager on the outer host.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness import cli
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.jcode import parse_jcode
from agent_harness.jcode_probe import (DUMMY_KEY, PROBE_BYTES, PROBE_FINAL_TEXT, _ScriptedServer,
                                       jcode_doctor_report, jcode_sandbox_probe)

REAL_KEY_SECRET = "REAL-SECRET-must-never-be-read"

# A scripted stand-in for the real jcode CLI. `version --json` reports the
# pinned semver; `run` performs one model turn against the scripted
# OpenAI-compatible server named in its JCODE_HOME/config.toml (dummy key
# only, localhost only), executes the returned bash tool call in its working
# directory, returns the tool result, and prints the ndjson events the
# harness parses. A `mode` file beside the binary selects success or a clean
# failure (wrong final text, no tool write) for evidence-keeping tests.
FAKE_PROBE_JCODE = '''#!/usr/bin/env python3
import json, os, re, subprocess, sys, urllib.request

here = os.path.dirname(os.path.realpath(__file__))
mode = open(os.path.join(here, "mode")).read().strip()

if len(sys.argv) > 1 and sys.argv[1] == "version":
    print(json.dumps({"semver": "0.99.1", "git_hash": "fake", "release_build": True}))
    sys.exit(0)

def option(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None

home = os.environ["JCODE_HOME"]
config = open(os.path.join(home, "config.toml")).read()
base_url = re.search(r'base_url = "(.+)"', config).group(1)
key_env = re.search(r'api_key_env = "(.+)"', config).group(1)
model = option("-m")
tools = option("--tools").split(",") if option("--tools") else []
with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
    json.dump({"argv": sys.argv, "env": dict(os.environ)}, seen)

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def ask(messages):
    body = {"model": model, "reasoning_effort": "max", "thinking": {"type": "enabled"},
            "stream": True,
            "tools": [{"type": "function", "function": {"name": name, "parameters": {}}}
                      for name in tools],
            "messages": messages}
    request = urllib.request.Request(base_url + "/chat/completions",
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + os.environ.get(key_env, "")})
    events = []
    for line in opener.open(request, timeout=30).read().decode().split("\\n"):
        if line.startswith("data: ") and line != "data: [DONE]":
            events.append(json.loads(line[6:]))
    return events

def text_and_call(events):
    text, call = "", None
    for event in events:
        delta = (event.get("choices") or [{}])[0].get("delta") or {}
        text += delta.get("content") or ""
        for entry in delta.get("tool_calls") or []:
            call = entry["function"]
    return text, call

def emit(event):
    print(json.dumps(event), flush=True)

prompt = sys.argv[-1]
sid = "probe-sess-1"
emit({"type": "start", "session_id": sid, "provider": option("--provider-profile"), "model": model})
first = ask([{"role": "user", "content": prompt}])
_, call = text_and_call(first)
args = json.loads(call["arguments"])
emit({"type": "tool_start", "id": "t1", "name": call["name"]})
emit({"type": "tool_input", "id": "t1", "delta": call["arguments"]})
emit({"type": "tool_exec", "id": "t1", "name": call["name"]})
command = args["command"] if mode == "ok" else "true"
done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True)
emit({"type": "tool_done", "id": "t1", "name": call["name"], "output": done.stdout + done.stderr,
      "error": None if done.returncode == 0 else "exit " + str(done.returncode)})
emit({"type": "message_end", "stop_reason": "tool_calls"})
second = ask([{"role": "user", "content": prompt},
              {"role": "assistant", "content": None,
               "tool_calls": [{"id": "call_probe", "type": "function", "function": call}]},
              {"role": "tool", "tool_call_id": "call_probe", "content": done.stdout}])
final, _ = text_and_call(second)
if mode != "ok":
    final = "the wrong final text on purpose"
emit({"type": "text_delta", "text": final})
emit({"type": "message_end", "stop_reason": "stop"})
emit({"type": "done", "text": final, "session_id": sid,
      "provider": option("--provider-profile"), "model": model,
      "usage": {"input_tokens": 10, "output_tokens": 5}})
'''


class JcodeDoctorTestCase(unittest.TestCase):
    """A configured profile home, a fake jcode binary and a real key file."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake = self.bin / "jcode"
        self.fake.write_text(FAKE_PROBE_JCODE)
        self.fake.chmod(0o700)
        (self.bin / "mode").write_text("ok\n")
        self.key_file = self.root / "zai.env"
        self.key_file.write_text(f"ZHIPU_API_KEY='{REAL_KEY_SECRET}'\n")
        self.base = self.root / "base"
        self.base.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def config(self, *, runtime="jcode", **jcode):
        cfg = Config(profile="manager", pi_bin="/usr/bin/true", codex_bin="/usr/bin/true",
                     claude_bin="/usr/bin/true", scratch_dir=str(self.root / "scratch"),
                     jcode={"bin": str(self.fake), "env_file": str(self.key_file),
                            "api_key_env": "ZHIPU_API_KEY",
                            "base_url": "https://api.z.ai/api/coding/paas/v4", **jcode},
                     worker_runtime=runtime)
        return cfg

    def guard_key_file(self):
        """Fail loudly if anything reads the configured key file's contents."""
        key_file = self.key_file
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            if Path(path) == key_file:
                raise AssertionError("the configured jcode key file was read")
            return original(path, *args, **kwargs)

        return mock.patch.object(Path, "read_text", read_text)


class JcodeDoctorReportTests(JcodeDoctorTestCase):
    def test_ready_report_is_metadata_only_and_never_opens_the_key_file(self):
        cfg = self.config()
        with self.guard_key_file():
            report = jcode_doctor_report(cfg)
        self.assertTrue(report["selected"])
        self.assertTrue(report["ready"])
        self.assertEqual(report["version"], "0.99.1")
        self.assertTrue(report["tested"])
        self.assertEqual(report["model"], ["glm-5.3-flash", "max"])
        self.assertTrue(report["env_file_exists"])
        self.assertNotIn("problems", report)
        self.assertNotIn(REAL_KEY_SECRET, json.dumps(report))

    def test_missing_binary_is_reported_not_raised(self):
        report = jcode_doctor_report(self.config(bin=str(self.bin / "absent")))
        self.assertFalse(report["ready"])
        self.assertFalse(report["tested"])
        self.assertTrue(any("not found" in problem for problem in report["problems"]))
        self.assertTrue(report["next"])

    def test_untested_version_is_reported_with_both_versions(self):
        (self.bin / "mode").write_text("ok\n")
        untested = self.bin / "jcode-old"
        untested.write_text(FAKE_PROBE_JCODE.replace('"semver": "0.99.1"', '"semver": "0.98.0"'))
        untested.chmod(0o700)
        report = jcode_doctor_report(self.config(bin=str(untested)))
        self.assertFalse(report["ready"])
        self.assertFalse(report["tested"])
        self.assertEqual(report["version"], "0.98.0")
        self.assertIn("0.98.0", report["problems"][0])
        self.assertIn("0.99.1", report["problems"][0])

    def test_missing_key_file_is_reported_stat_only(self):
        report = jcode_doctor_report(self.config(env_file=str(self.root / "gone.env")))
        self.assertFalse(report["ready"])
        self.assertFalse(report["env_file_exists"])
        self.assertTrue(any("missing" in problem for problem in report["problems"]))
        self.assertIn("ZHIPU_API_KEY", report["next"])

    def test_unselected_optional_jcode_problems_do_not_mark_the_profile(self):
        # A Pi-only profile with a broken optional jcode still reports plainly.
        report = jcode_doctor_report(self.config(runtime="pi", bin=str(self.bin / "absent")))
        self.assertFalse(report["selected"])
        self.assertFalse(report["ready"])
        self.assertEqual(report["bin"], str(self.bin / "absent"))


class DoctorCliTests(JcodeDoctorTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home),
                                          "XDG_CONFIG_HOME": str(self.root / "config"),
                                          "XDG_STATE_HOME": str(self.root / "state")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TRYPULACION_HOME", None)

    def doctor(self, *flags, cfg=None):
        (cfg or self.config()).save(self.home / "config.json")
        output, error = io.StringIO(), io.StringIO()
        code = None
        # Run from the test root: the repository's own .trypulacion/config.json must not leak in.
        with contextlib.chdir(self.root), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(error):
            with self.guard_key_file():
                try:
                    cli.main(["--home", str(self.home), "doctor", *flags])
                except SystemExit as exit_request:
                    code = exit_request.code
        return code, output.getvalue(), error.getvalue()

    def test_doctor_reports_compatibility_for_roles_and_fallbacks(self):
        code, out, _ = self.doctor()
        report = json.loads(out)["compatibility"]
        self.assertEqual(report["worker"]["runtime"], "jcode")
        self.assertEqual(report["worker"]["version"], "0.99.1")
        self.assertTrue(report["worker"]["version_tested"])
        self.assertIn("manager", report)
        self.assertIn("reviewer", report)
        self.assertIn("fallback", report["manager"])
        self.assertNotEqual(code, 1)

    def test_untested_codex_fallback_warns_without_refusing(self):
        cfg = self.config(runtime="pi")
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\necho 'codex-cli 9.9.9'\n")
        codex.chmod(0o700)
        cfg.codex_bin = str(codex)
        cfg.roles = {"worker": {"runtime": "pi", "fallback": {
            "runtime": "codex", "model": "test-model", "effort": "high"}}}
        code, out, _ = self.doctor(cfg=cfg)
        fallback = json.loads(out)["compatibility"]["worker"]["fallback"]
        self.assertEqual(fallback["version"], "9.9.9")
        self.assertEqual(fallback["tier"], "tested")
        self.assertFalse(fallback["version_tested"])
        self.assertIn("0.171.0", fallback["warning"])
        self.assertNotEqual(code, 1)

    def test_ocr_version_and_missing_manager_are_reported(self):
        cfg = self.config(runtime="pi")
        ocr = self.bin / "ocr"
        ocr.write_text("#!/bin/sh\necho 'open-code-review v1.13.5'\n")
        ocr.chmod(0o700)
        cfg.ocr_bin = "ocr"
        cfg.claude_bin = str(self.bin / "missing")
        cfg.roles = {"reviewer": {"runtime": "ocr", "model": "test", "effort": "high"}}
        with mock.patch.dict(os.environ, {"PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}):
            _, out, _ = self.doctor(cfg=cfg)
        report = json.loads(out)["compatibility"]
        self.assertEqual(report["reviewer"]["version"], "1.13.5")
        self.assertTrue(report["reviewer"]["version_tested"])
        self.assertIsNone(report["manager"]["version"])
        self.assertFalse(report["manager"]["version_tested"])

    def test_pi_and_claude_versions_are_read_from_their_clis(self):
        cfg = self.config(runtime="pi")
        for name, version in (("pi", "1.5.0"), ("claude", "2.1.331 (Claude Code)")):
            binary = self.bin / name
            binary.write_text(f"#!/bin/sh\necho '{version}'\n")
            binary.chmod(0o700)
            setattr(cfg, name + "_bin", str(binary))
        _, out, _ = self.doctor(cfg=cfg)
        report = json.loads(out)["compatibility"]
        self.assertEqual(report["manager"]["version"], "2.1.331")
        self.assertTrue(report["manager"]["version_tested"])
        self.assertEqual(report["worker"]["version"], "1.5.0")
        self.assertTrue(report["worker"]["version_tested"])
        self.assertEqual(report["reviewer"]["tier"], "experimental")
        self.assertFalse(report["reviewer"]["version_tested"])

    def test_plain_doctor_reports_the_runtime_and_never_reads_the_key(self):
        code, out, _ = self.doctor()
        self.assertNotEqual(code, 1)
        report = json.loads(out)
        self.assertEqual(report["roles"]["worker_runtime"], "jcode")
        self.assertTrue(report["jcode"]["selected"])
        self.assertTrue(report["jcode"]["ready"])
        self.assertNotIn(REAL_KEY_SECRET, out)

    def test_selected_broken_jcode_fails_plain_doctor_actionably(self):
        code, out, err = self.doctor(cfg=self.config(bin=str(self.bin / "absent")))
        self.assertEqual(code, 1)
        self.assertIn("selected jcode worker runtime is not usable", err)
        self.assertIn("not found", err)
        self.assertFalse(json.loads(out)["jcode"]["ready"])

    def test_unselected_broken_jcode_keeps_a_pi_only_doctor_green(self):
        code, out, err = self.doctor(cfg=self.config(runtime="pi", bin=str(self.bin / "absent")))
        self.assertNotEqual(code, 1)
        report = json.loads(out)
        self.assertEqual(report["roles"]["worker_runtime"], "pi")
        self.assertFalse(report["jcode"]["selected"])
        self.assertFalse(report["jcode"]["ready"])

    def test_sandbox_probe_runs_only_for_a_selected_jcode_and_fails_doctor(self):
        with mock.patch.object(cli.WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "jcode_sandbox_probe", return_value={"ok": False}) as probe:
            code, _, err = self.doctor("--sandbox")
        self.assertEqual(code, 1)
        self.assertIn("offline jcode sandbox probe failed", err)
        probe.assert_called_once()

    def test_sandbox_probe_pass_keeps_doctor_green_and_pi_skips_it(self):
        with mock.patch.object(cli.WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "jcode_sandbox_probe", return_value={"ok": True}) as probe:
            code, out, _ = self.doctor("--sandbox")
        self.assertNotEqual(code, 1)
        self.assertTrue(json.loads(out)["sandbox"]["jcode"]["ok"])
        with mock.patch.object(cli.WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "jcode_sandbox_probe", return_value={"ok": True}) as probe:
            code, _, _ = self.doctor("--sandbox", cfg=self.config(runtime="pi"))
        self.assertNotEqual(code, 1)
        probe.assert_not_called()


class ScriptedServerTests(unittest.TestCase):
    """The probe's scripted server, in-process against 127.0.0.1."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.log = Path(self.temp.name) / "requests.ndjson"

    def tearDown(self):
        self.temp.cleanup()

    def post(self, port, body):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                         data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": "Bearer dummy"})
        return opener.open(request, timeout=10).read().decode()

    def test_script_answers_tool_then_text_and_logs_without_auth(self):
        server = _ScriptedServer(self.log)
        try:
            port = server.start()
            first = self.post(port, {"model": "glm-5.3-flash", "stream": True, "tools": []})
            self.assertIn('"name": "bash"', first)
            self.assertIn("[DONE]", first)
            second = self.post(port, {"model": "glm-5.3-flash", "stream": True})
            self.assertIn(PROBE_FINAL_TEXT, second)
            requests = server.requests()
        finally:
            server.stop()
        self.assertEqual([entry["i"] for entry in requests], [0, 1])
        self.assertTrue(all("authorization" not in {k.lower() for k in entry["headers"]}
                            for entry in requests))


class ProbePlumbingTests(JcodeDoctorTestCase):
    """Readiness checks are portable; launches require the outer host."""

    def probe(self, *, mode="ok", **kwargs):
        host_only.skip_unless_outer_host(self)
        (self.bin / "mode").write_text(mode + "\n")
        return jcode_sandbox_probe(self.config(), self.base, timeout=90, **kwargs)

    def test_offline_probe_passes_with_exact_bytes_and_request_parity(self):
        result = self.probe()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["confined"])
        self.assertTrue(all(result["checks"].values()), result["checks"])
        self.assertEqual(result["version"], "0.99.1")
        # Success cleans up its own scratch tree.
        self.assertEqual(list(self.base.glob("jcode-*")), [])

    def test_probe_uses_only_the_dummy_key_and_never_the_real_file(self):
        result = self.probe(mode="fail")
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["tool_write_bytes"])
        self.assertFalse(result["checks"]["final_answer_exact"])
        evidence = Path(result["evidence"])
        self.assertTrue(evidence.is_dir(), "failed evidence is kept")
        seen = json.loads((evidence / "scratch" / "tmp" / "seen.json").read_text())
        self.assertEqual(seen["env"]["HARNESS_ZAI_KEY"], DUMMY_KEY)
        config = (evidence / "scratch" / "jcode-home" / "config.toml").read_text()
        self.assertIn("127.0.0.1", config)
        self.assertNotIn(REAL_KEY_SECRET, config)
        for path in sorted(evidence.rglob("*")):
            if path.is_file():
                self.assertNotIn(REAL_KEY_SECRET, path.read_text(errors="replace"), str(path))

    def test_missing_binary_is_needs_setup_without_any_run(self):
        result = jcode_sandbox_probe(self.config(bin=str(self.bin / "absent")), self.base, timeout=90)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "needs_setup")
        self.assertTrue(any("not found" in problem for problem in result["problems"]))
        self.assertEqual(list(self.base.glob("jcode-*")), [])

    def test_untested_version_is_needs_setup_without_any_run(self):
        untested = self.bin / "jcode-old"
        untested.write_text(FAKE_PROBE_JCODE.replace('"semver": "0.99.1"', '"semver": "0.99.0"'))
        untested.chmod(0o700)
        result = jcode_sandbox_probe(self.config(bin=str(untested)), self.base, timeout=90)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "needs_setup")
        self.assertIn("not a tested worker version", result["problems"][0])

    def test_probe_preserves_the_caller_environment(self):
        before = dict(os.environ)
        self.assertTrue(self.probe()["ok"])
        self.assertEqual(os.environ, before)


class ConfinedProbeTests(JcodeDoctorTestCase):
    """The probe under real Seatbelt (OUTER-HOST-ONLY): the actual worker
    profile with A1-A8 protections plus outbound denial except localhost."""

    def setUp(self):
        host_only.skip_unless_outer_host(
            self, why="the confined jcode probe needs a real nested sandbox-exec profile")
        super().setUp()

    def test_confined_fake_jcode_probe_holds(self):
        result = jcode_sandbox_probe(self.config(), self.base, timeout=120)
        self.assertTrue(result["confined"])
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["checks"]["profile_rules_present"])
        self.assertEqual(list(self.base.glob("jcode-*")), [])

    def test_probe_fixture_under_protected_runtime_remains_writable(self):
        runtime = self.base / "controller-runtime"
        runtime.mkdir()
        result = jcode_sandbox_probe(self.config(), runtime / "doctor", timeout=30)
        self.assertTrue(result["ok"], result)

    def test_probe_profile_keeps_git_and_surrounding_runtime_read_only(self):
        (self.bin / "mode").write_text("fail\n")
        runtime = self.base / "controller-runtime"
        runtime.mkdir()
        state = runtime / "state.sqlite3"
        state.write_text("precious state\n")
        result = jcode_sandbox_probe(self.config(), runtime / "doctor", timeout=30)
        evidence = Path(result["evidence"])
        config = evidence / "repo" / ".git" / "config"
        for path in (state, config):
            before = path.read_bytes()
            run = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(evidence / "probe.sb"), sys.executable,
                 "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).write_text('changed')", str(path)],
                capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0, path)
            self.assertEqual(path.read_bytes(), before)


class RealJcodeProbeTests(JcodeDoctorTestCase):
    """The real installed jcode, offline and localhost-only (OUTER-HOST-ONLY)."""

    def setUp(self):
        host_only.skip_unless_outer_host(
            self, why="the real-jcode probe runs under a real nested sandbox-exec profile")
        super().setUp()

    def test_real_jcode_offline_probe_against_the_scripted_server(self):
        report = jcode_doctor_report(Config())
        if not report["resolved"] or not report["tested"]:
            self.skipTest("real jcode 0.99.1 is not installed on this host")
        cfg = self.config(bin=report["resolved"])
        cfg.worker_tools = ["read"]  # the controlled probe chooses its own single bash tool
        result = jcode_sandbox_probe(cfg, self.base, timeout=60)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["version"], "0.99.1")
        self.assertTrue(all(result["checks"].values()), result["checks"])


if __name__ == "__main__":
    unittest.main()
