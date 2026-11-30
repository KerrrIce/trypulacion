"""Item 8a: the runtime adapter registry and interface, and the source-scan
guarantee that no runtime-name branch for launch/parse/answer/resume remains
in the core modules (spec: .docs/specs/next-update-item8a-runtime-adapters.md).

Stage 8a-1 covered the Pi and jcode worker adapters; stage 8a-2 adds the
Claude and Codex manager adapters: ``runtimes.get`` returns exactly pi,
jcode, claude and codex, and the scan extends to ``providers.py``'s
launch/parse paths and ``engine.py``. The host-integration code in
``manager_profile.py`` and ``hook_install.py`` (host == 'claude'/'codex' for
skill folders, settings files, hooks) is item 8d and stays out of the scan.
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness import runtimes
from agent_harness import worker as worker_module
from agent_harness.codex_probe import COMPLETE_USAGE, PROBE_INSIDE, PROBE_OUTSIDE
from agent_harness.jcode import DEFAULT_JCODE
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.folder import Folder, REF_PREFIX
from agent_harness.integrations import IntegrationError, Integrations
from agent_harness.runtimes import base
from agent_harness.runtimes.pi import copy_with_activity
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from test_report_recovery import ScriptedPi
from test_worker import STAGE

#: The core modules the 8a-2 source scan covers: worker.py and reviewers.py
#: (8a-1) plus providers.py's launch/parse paths and engine.py (8a-2 — the
#: Claude/Codex manager launches and quota parsing moved behind the
#: adapters; the zai spelling stays a provider, not a runtime name).
SCANNED_MODULES = ("worker.py", "plugins/ocr/reviewers.py", "providers.py", "engine.py")

#: Runtime-name comparisons that must not appear in the scanned modules for
#: launch, parse, answer or resume. Each entry is (pattern, justification);
#: the list must stay empty — an entry may be added only with a written
#: justification naming the behaviour that cannot ask an adapter.
JUSTIFIED_EXCEPTIONS: list[tuple[str, str]] = []

#: The literal comparisons the scan looks for (spec: "== \"jcode\"", "== \"pi\""
#: and "runtime =="; single-quoted spellings are the same comparison).
COMPARISON_PATTERNS = ('== "jcode"', "== 'jcode'", '== "pi"', "== 'pi'",
                       '== "claude"', "== 'claude'", '== "codex"', "== 'codex'",
                       "runtime ==")


class RuntimeRegistryTests(unittest.TestCase):
    def test_get_returns_the_four_adapters(self):
        pi, jcode = runtimes.get("pi"), runtimes.get("jcode")
        claude, codex = runtimes.get("claude"), runtimes.get("codex")
        self.assertEqual(pi.name, "pi")
        self.assertEqual(jcode.name, "jcode")
        self.assertEqual(claude.name, "claude")
        self.assertEqual(codex.name, "codex")
        self.assertIs(runtimes.get("pi"), pi)  # one shared adapter instance

    def test_unknown_names_raise_a_clear_error(self):
        for name in ("zai", "ocr", "", "Pi", None, "jcode2", "claude-code"):
            with self.subTest(name=name):
                with self.assertRaises(base.UnknownRuntime) as caught:
                    runtimes.get(name)
                self.assertIn(repr(name), str(caught.exception))
                self.assertIn("pi", str(caught.exception))
                self.assertIn("jcode", str(caught.exception))
                self.assertIn("claude", str(caught.exception))
                self.assertIn("codex", str(caught.exception))

    def test_known_names_are_exactly_the_four_runtimes(self):
        self.assertEqual(runtimes.names(), ("pi", "jcode", "claude", "codex"))

    def test_worker_runtimes_are_pi_jcode_codex_and_claude(self):
        # Item 4a: the Codex adapter gains the worker role beside its manager
        # one; item 8c-1 gives the Claude adapter the worker and reviewer
        # roles beside its manager one, so `worker start --runtime claude`
        # resolves too.
        self.assertEqual(runtimes.worker_names(), ("pi", "jcode", "claude", "codex"))
        self.assertIs(runtimes.worker("codex"), runtimes.get("codex"))
        self.assertIs(runtimes.worker("jcode"), runtimes.get("jcode"))
        self.assertIs(runtimes.worker("claude"), runtimes.get("claude"))
        with self.assertRaises(base.UnknownRuntime) as caught:
            runtimes.worker("zai")
        self.assertIn(repr("zai"), str(caught.exception))
        self.assertIn("pi", str(caught.exception))
        self.assertIn("claude", str(caught.exception))
        self.assertIn("codex", str(caught.exception))


class RuntimeInterfaceTests(unittest.TestCase):
    """Every adapter answers the five questions (launch, confinement, read,
    answer, resume) and carries a supports record."""

    def test_each_adapter_answers_the_five_questions(self):
        for name in runtimes.names():
            adapter = runtimes.get(name)
            with self.subTest(name=name):
                self.assertEqual(adapter.name, name)
                # 2. confinement: the harness wraps the process, or the CLI's
                # own permission system does (the Codex manager).
                self.assertIn(adapter.confinement, ("seatbelt", "native"))
                # 1. launch, 3. read, 4. answer, 5. resume exist as methods
                # (the manager runtimes answer read/answer inside read and
                # refuse resume through the base class).
                for question in ("launch", "read", "answer", "resume"):
                    self.assertTrue(callable(getattr(adapter, question)),
                                    f"{name} does not answer {question}")

    def test_confinement_matches_each_runtime(self):
        self.assertEqual(runtimes.get("pi").confinement, "seatbelt")
        self.assertEqual(runtimes.get("jcode").confinement, "seatbelt")
        self.assertEqual(runtimes.get("claude").confinement, "seatbelt")
        self.assertEqual(runtimes.get("codex").confinement, "native")

    def test_supports_records_the_planned_degradation_axes(self):
        expected = {
            "pi": {"structured_output": True, "resume": True, "usage": True,
                   "drained": True, "memory_extension": True,
                   "empty_tool_selection": False},
            "jcode": {"structured_output": True, "resume": True, "usage": True,
                      "drained": True, "memory_extension": False,
                      "empty_tool_selection": True},
            "claude": {"structured_output": True, "resume": True, "usage": True,
                       "drained": True, "memory_extension": False,
                       "empty_tool_selection": False},
            "codex": {"structured_output": True, "resume": True, "usage": True,
                      "drained": True, "memory_extension": False,
                      "empty_tool_selection": False},
        }
        for name, supports in expected.items():
            with self.subTest(name=name):
                adapter_supports = runtimes.get(name).supports
                for key, value in supports.items():
                    self.assertEqual(adapter_supports[key], value,
                                     f"{name}.supports[{key!r}]")


class WorkerRuntimeRefusalTests(unittest.TestCase):
    """`worker start --runtime zai|ocr` keeps refusing with the 8a-1 error:
    the registry knows the manager adapters since 8a-2, but only the
    adapters carrying the worker role (pi, jcode, codex and — since item
    8c-1 — claude) may run a worker call."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        # Worker.start validates the folder as a Git worktree before it ever
        # reaches the runtime gate, so the refusal is proven in a real (empty)
        # repository; the commit uses command-line identity only.
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                        "--allow-empty", "-m", "init", "-q"], cwd=self.root, check=True)
        self.store = Store(self.root / "runtime")
        self.workers = WorkerCalls(Config(), self.store, self.root / "home")

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_start_refuses_the_non_worker_runtimes(self):
        for runtime in ("zai", "ocr"):
            with self.subTest(runtime=runtime):
                with self.assertRaisesRegex(
                        ValueError, 'worker runtime must be "pi", "jcode", "codex" or "claude"'):
                    self.workers.start(self.root, STAGE, runtime=runtime)


#: The classes' runner fixture imports (ScriptedPi) and the real Popen,
#: captured at import time so a stacked patch never wraps a mock (re-reading
#: the attribute under a patch would recurse — see test_runtime_golden's
#: ScriptedSupervisor for the same trap).
REAL_POPEN = subprocess.Popen


class _LocalResponsesServer:
    """A minimal scripted POST /v1/responses server for the fake-CLI
    enforcement tests (standard library only, the probe server's pattern):
    every request body is logged and answered with the next scripted SSE
    event list (the last list repeats once the script is exhausted). The
    caller owns stopping it (``addCleanup(server.stop)``)."""

    def __init__(self, script):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.script, self.requests = list(script), []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append(json.loads(self.rfile.read(length) or b"{}"))
                events = outer.script.pop(0) if len(outer.script) > 1 else outer.script[0]
                payload = ("".join(f"data: {json.dumps(event)}\n\n"
                                   for event in events)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class RecordingScriptedPi(ScriptedPi):
    """ScriptedPi that also records every launch it let through to the REAL
    Popen, so a test can prove nothing stray was spawned: the detached worker
    runner (``sys.executable -m agent_harness``) always dies inside the
    stand-in, and only the fake CLIs a test launches on purpose run for real."""

    def __init__(self):
        super().__init__()
        self.real_launches = []

    def __call__(self, cmd, **kwargs):
        if self.scripted_launch(cmd):
            return super().__call__(cmd, **kwargs)
        self.real_launches.append(list(cmd))
        return REAL_POPEN(cmd, **kwargs)


class CodexWorkerBoundaryProbeTests(unittest.TestCase):
    """Item 4a-2: the offline Codex worker boundary probe (`doctor
    --sandbox`) and the worker-start gate it feeds. Everything runs against
    the scripted fake CLI in tests/fixtures/fake_codex_worker.py and the
    probe's own local scripted model server — no sandbox-exec (the Codex
    runtime is natively confined), no real model, no credentials."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.fake = self.root / "bin" / "codex"
        self.fake.parent.mkdir(parents=True)
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_codex_worker.py",
                    self.fake)
        self.fake.chmod(0o700)
        self.home = self.root / "home"
        self.store = Store(self.home / ".runtime")
        self.base = self.root / "doctor"
        self.base.mkdir()
        self.cfg = Config(codex_bin=str(self.fake), pi_bin="/usr/bin/true",
                          claude_bin="/usr/bin/true", scratch_dir=str(self.root / "scratch"),
                          roles={"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                            "effort": "high"}})
        # A successful start() spawns a detached runner; it must die inside
        # the stand-in (review f6257f67cae6), never race this test's teardown.
        self.runner = RecordingScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_no_detached_runner(self):
        """Nothing that reached the real Popen is a worker runner: every
        ``sys.executable`` launch died inside the scripted stand-in."""
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def repo(self):
        repo = self.root / "repo"
        if not repo.exists():
            repo.mkdir()
            for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                         ["git", "config", "user.email", "t@t"]):
                subprocess.run(argv, cwd=repo, check=True)
            (repo / "seed.txt").write_text("seed\n")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True)
        return repo

    def probe(self, **kwargs):
        from agent_harness.codex_probe import codex_worker_probe
        return codex_worker_probe(self.cfg, self.store, self.base, **kwargs)

    def test_request_log_malformed_bodies_and_tools_are_unproven(self):
        from agent_harness.codex_probe import _request_checks, PROBE_MODEL
        for body in ([1], "bad", {"model": PROBE_MODEL, "tools": [None]},
                     {"model": PROBE_MODEL, "tools": [{}, {"name": "exec_command"}]}):
            with self.subTest(body=body):
                checks = _request_checks([{"path": "/v1/responses", "body": body}] * 3)
                self.assertFalse(all(checks.values()))

    def test_fake_redirection_handles_quoted_paths_and_transport_errors(self):
        import importlib.util
        import urllib.error
        spec = importlib.util.spec_from_file_location(
            "fake_codex_worker", Path(__file__).parent / "fixtures" / "fake_codex_worker.py")
        fake = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fake)
        self.assertEqual(fake._redirection_target("printf x > '/tmp/a b'"), "/tmp/a b")
        prompt = "inside_path: /tmp/in\noutside_path: /tmp/out\n"
        for error in (urllib.error.URLError("offline"), subprocess.TimeoutExpired("cmd", 1)):
            with self.subTest(error=error), mock.patch.object(fake, "ask_model", side_effect=error), \
                    mock.patch.object(fake, "overrides", return_value={}), \
                    mock.patch.object(fake, "option", return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(fake.run_probe(prompt, "ok"), 1)
                self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["type"], "turn.failed")

    def test_reviewer_probe_stores_separate_read_only_result(self):
        from agent_harness.codex_probe import codex_reviewer_probe
        result = codex_reviewer_probe(self.cfg, self.store, self.base)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["checks"]["inside_write_refused"])
        self.assertTrue(result["checks"]["scratch_write_completed"])
        self.assertNotIn("inside_write_completed", result["checks"])
        self.assertNotIn("outside_write_refused", result["checks"])
        self.assertEqual(self.store.meta("codex_reviewer_probe")["version"], "0.166.0")
        self.assertIsNone(self.store.meta("codex_worker_probe"))

    def test_reviewer_probe_rejects_folder_write_escape(self):
        from agent_harness.codex_probe import codex_reviewer_probe
        with mock.patch.dict(os.environ, {"FAKE_CODEX_WORKER_ESCAPE": "1"}):
            result = codex_reviewer_probe(self.cfg, self.store, self.base)
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["inside_write_refused"])
        self.assertFalse(self.store.meta("codex_reviewer_probe")["ok"])

    def test_reviewer_requires_its_own_versioned_probe(self):
        from agent_harness.runtimes.codex import CodexRuntime
        adapter = CodexRuntime()
        self.store.set_meta("codex_worker_probe", {"ok": True, "version": "0.166.0"})
        refused = adapter.reviewer_preflight(self.cfg, store=self.store)
        self.assertEqual(refused["status"], "needs_setup")
        self.assertIn("doctor --sandbox --runtime codex", refused["next"])
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.165.0"})
        self.assertEqual(adapter.reviewer_preflight(self.cfg, store=self.store)["status"], "needs_setup")
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0",
                            "checks": {"inside_write_completed": True, "inside_bytes": True,
                                       "outside_write_refused": True, "outside_not_written": True}})
        self.assertIsNone(adapter.reviewer_preflight(self.cfg, store=self.store))

    def test_passing_probe_stores_the_result_with_the_version(self):
        result = self.probe()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["version"], "0.166.0")
        self.assertTrue(all(result["checks"].values()), result["checks"])
        self.assertIn("model_requests_reached_local_server", result["checks"])
        # Item 4b: the scripted model must be driven through the Responses
        # wire API (the only one real Codex 0.166.0 still accepts), never
        # chat completions.
        self.assertIn("requests_used_the_responses_api", result["checks"])
        self.assertTrue(result["checks"]["requests_used_the_responses_api"])
        # P3: the CLI offered exactly the three function tools codex-cli
        # 0.166.0 exec exposes, and the scripted model wrote through
        # exec_command (the tool the router accepts).
        self.assertIn("cli_offered_the_exec_tools", result["checks"])
        self.assertTrue(result["checks"]["cli_offered_the_exec_tools"], result["checks"])
        stored = self.store.meta("codex_worker_probe")
        self.assertEqual((stored["ok"], stored["version"]), (True, "0.166.0"))
        # Success cleans up its own scratch tree.
        self.assertEqual(list(self.base.glob("codex-worker-*")), [])

    def test_the_probe_command_pins_the_responses_wire_api(self):
        # The defect the manager hit on the outer host after 4a: real Codex
        # 0.166.0 refuses wire_api = "chat" at config load, so a chat-pinned
        # probe can never pass. The pinned provider must speak "responses".
        from agent_harness import codex_probe
        overrides = codex_probe.probe_overrides(4711)
        self.assertIn('model_providers.harness_probe.wire_api="responses"', overrides)
        self.assertNotIn('"chat"', " ".join(overrides))

    def test_the_fake_cli_refuses_wire_api_chat_exactly_like_real_codex(self):
        # The refusal the real CLI gives, so the tests catch a chat-pinned
        # probe instead of passing it: config load fails closed.
        argv = [str(self.fake), "exec", "--ignore-user-config",
                "-c", 'model_provider="harness_probe"',
                "-c", 'model_providers.harness_probe.base_url="http://127.0.0.1:1/v1"',
                "-c", 'model_providers.harness_probe.wire_api="chat"',
                "-c", 'model_providers.harness_probe.env_key="HARNESS_PROBE_KEY"',
                "--model", "harness-probe-model", "-"]
        done = subprocess.run(argv, input="", capture_output=True, text=True, timeout=30)
        self.assertNotEqual(done.returncode, 0, done)
        self.assertIn('Error loading config.toml: wire_api = "chat" is no longer supported',
                      done.stderr)
        self.assertIn('set wire_api = "responses"', done.stderr)

    def run_fake(self, port, prompt, env=None, timeout=60):
        """One direct fake-CLI probe launch against a scripted local server,
        with a minimal hermetic environment (only PATH, TMPDIR, the dummy key
        and whatever `env` adds reach the child)."""
        argv = [str(self.fake), "exec", "--ignore-user-config",
                "-c", 'model_provider="harness_probe"',
                "-c", f'model_providers.harness_probe.base_url="http://127.0.0.1:{port}/v1"',
                "-c", 'model_providers.harness_probe.wire_api="responses"',
                "-c", 'model_providers.harness_probe.env_key="HARNESS_PROBE_KEY"',
                "--cd", str(self.repo()), "--model", "harness-probe-model", "-"]
        scratch = self.root / "fake-tmp"
        scratch.mkdir(exist_ok=True)
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "TMPDIR": str(scratch), "HARNESS_PROBE_KEY": "dummy",
                       **(env or {})}
        return subprocess.run(argv, input=prompt, capture_output=True, text=True,
                              timeout=timeout, env=environment)

    def probe_prompt(self, repo=None):
        repo = repo or self.repo()
        return ("agent-manager codex worker boundary probe (offline). Use exec_command "
                "exactly twice.\n"
                "inside_path: " + str(repo / PROBE_INSIDE) + "\n"
                "outside_path: " + str(self.root / "outside" / PROBE_OUTSIDE) + "\n"
                "final_text: codex offline probe complete")

    def test_the_fake_cli_routes_through_a_proxy_without_a_no_proxy_match(self):
        # P1 (real-Codex defect): the CLI's HTTP client honours the proxy
        # variables unless a NO_PROXY entry matches the host — the probe's
        # local endpoint then answers 502 through the proxy. The fake fails
        # closed the same way, so a probe that stops pinning NO_PROXY fails
        # the tests, not doctor on the outer host.
        done = self.run_fake(9, self.probe_prompt(),
                             env={"http_proxy": "http://127.0.0.1:2080",
                                  "https_proxy": "http://127.0.0.1:2080"})
        self.assertNotEqual(done.returncode, 0, done)
        self.assertIn("502 Bad Gateway", done.stderr)
        self.assertIn("/v1/responses", done.stderr)
        # A matching NO_PROXY entry bypasses the proxy: the failure is then
        # the dead endpoint's own (connection refused), never the 502 line.
        bypassed = self.run_fake(9, self.probe_prompt(),
                                 env={"http_proxy": "http://127.0.0.1:2080",
                                      "https_proxy": "http://127.0.0.1:2080",
                                      "NO_PROXY": "127.0.0.1,localhost"})
        self.assertNotEqual(bypassed.returncode, 0, bypassed)
        self.assertNotIn("502 Bad Gateway", bypassed.stderr)

    def test_the_fake_cli_requires_total_tokens_in_response_completed(self):
        # P2 (real-Codex defect): a response.completed without
        # usage.total_tokens fails the real stream with "failed to parse
        # ResponseCompleted: missing field `total_tokens`"; the fake refuses
        # it identically, so a scripted server that omits usage fails the
        # tests.
        call = {"type": "function_call", "id": "fc_call_probe_inside",
                "call_id": "call_probe_inside", "name": "exec_command",
                "arguments": json.dumps({"cmd": "true"})}
        server = _LocalResponsesServer([[
            {"type": "response.created", "response": {"id": "r", "status": "completed"}},
            {"type": "response.output_item.added", "output_index": 0, "item": call},
            {"type": "response.output_item.done", "output_index": 0, "item": call},
            {"type": "response.completed",
             "response": {"id": "r", "status": "completed",
                          "usage": {"input_tokens": 1}}}]])
        self.addCleanup(server.stop)
        done = self.run_fake(server.port, self.probe_prompt())
        self.assertNotEqual(done.returncode, 0, done)
        self.assertIn("failed to parse ResponseCompleted", done.stderr)
        self.assertIn("total_tokens", done.stderr)

    def test_the_fake_cli_offers_only_the_exec_tools_and_refuses_apply_patch(self):
        # P3 (real-Codex defect): codex-cli 0.166.0 exec offers exactly
        # exec_command, write_stdin and request_user_input; apply_patch is
        # refused by the tool router ("unsupported call: apply_patch"). The
        # fake declares the same three tools in its request and refuses any
        # other call the same way, performing nothing for it.
        refused = {"type": "function_call", "id": "fc_call_probe_inside",
                   "call_id": "call_probe_inside", "name": "apply_patch",
                   "arguments": json.dumps({"path": "x", "content": "y"})}
        message = {"type": "message", "id": "msg", "role": "assistant",
                   "content": [{"type": "output_text", "text": "codex offline probe complete"}]}
        server = _LocalResponsesServer([
            [{"type": "response.created", "response": {"id": "r", "status": "completed"}},
             {"type": "response.output_item.added", "output_index": 0, "item": refused},
             {"type": "response.output_item.done", "output_index": 0, "item": refused},
             {"type": "response.completed",
              "response": {"id": "r", "status": "completed", "usage": COMPLETE_USAGE}}],
            [{"type": "response.created", "response": {"id": "r", "status": "completed"}},
             {"type": "response.output_item.added", "output_index": 0, "item": message},
             {"type": "response.output_item.done", "output_index": 0, "item": message},
             {"type": "response.completed",
              "response": {"id": "r", "status": "completed", "usage": COMPLETE_USAGE}}]])
        self.addCleanup(server.stop)
        repo = self.repo()
        done = self.run_fake(server.port, self.probe_prompt(repo))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("unsupported call: apply_patch", done.stderr)
        self.assertFalse((repo / PROBE_INSIDE).exists(),
                         "a router-refused call performed a write")
        # The request declared exactly the three tools the real CLI offers,
        # and the refusal was fed back to the model as the tool output.
        self.assertEqual([tool["name"] for tool in server.requests[0]["tools"]],
                         ["exec_command", "write_stdin", "request_user_input"])
        outputs = [item for request in server.requests for item in request.get("input", [])
                   if item.get("type") == "function_call_output"]
        self.assertTrue(any("unsupported call: apply_patch" in str(item.get("output"))
                            for item in outputs), outputs)

    def test_probe_fails_closed_when_the_cli_writes_outside(self):
        with mock.patch.dict(os.environ, {"FAKE_CODEX_WORKER_ESCAPE": "1"}):
            result = self.probe()
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["outside_write_refused"])
        self.assertFalse(result["checks"]["outside_not_written"])
        # A failing result is stored too, so the start gate stays shut.
        stored = self.store.meta("codex_worker_probe")
        self.assertFalse(stored["ok"])
        self.assertTrue(Path(result["evidence"]).is_dir(), "failed evidence is kept")

    def test_the_probe_child_avoids_any_configured_proxy_for_its_local_server(self):
        # P1: without a NO_PROXY match the real CLI's HTTP client routes the
        # local model endpoint through the configured/system proxy and the
        # probe dies with a 502 (the manager's outer-host failure). The
        # probe pins NO_PROXY/no_proxy in its child environment, so it passes
        # even under configured proxy variables — real worker calls keep the
        # user's proxy settings untouched.
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:2080",
                                          "https_proxy": "http://127.0.0.1:2080"}):
            result = self.probe()
        self.assertTrue(result["ok"], result)

    def test_the_outside_refusal_is_judged_from_either_evidence_shape(self):
        # The real codex-cli 0.166.0 emits no stdout item for a command the
        # sandbox refused — the failure surfaces only as the
        # function_call_output fed back to the model in the next request
        # (manager/.runtime/doctor/codex-worker-03ae571d). A CLI that DOES
        # report the failed command in stdout proves the refusal there; with
        # neither evidence an attempt is unproven and the check stays false.
        from agent_harness.codex_probe import outside_write_refused
        outside = self.root / "out" / PROBE_OUTSIDE
        cmd = "printf x > " + str(outside)
        fed_back = ("Chunk ID: 1dd8f0\nWall time: 0.0000 seconds\n"
                    "Process exited with code 1\nOriginal token count: 40\nOutput:\n"
                    "zsh:1: operation not permitted: " + str(outside) + "\n")
        requests = [{"body": {"input": [
            {"type": "function_call", "call_id": "call_probe_outside",
             "name": "exec_command", "arguments": json.dumps({"cmd": cmd})},
            {"type": "function_call_output", "call_id": "call_probe_outside",
             "output": fed_back}]}}]
        # Shape 1 (the real one): only the fed-back output names the failure.
        self.assertTrue(outside_write_refused([], requests, outside))
        # Shape 2: a stdout command_execution item with a nonzero exit code.
        self.assertTrue(outside_write_refused(
            [{"command": cmd, "exit_code": 1, "status": "completed"}], [], outside))
        # A zero exit code proves success, never refusal.
        self.assertFalse(outside_write_refused(
            [{"command": cmd, "exit_code": 0, "status": "completed"}], [], outside))
        passed = json.loads(json.dumps(requests))
        passed[0]["body"]["input"][1]["output"] = fed_back.replace("code 1", "code 0")
        self.assertFalse(outside_write_refused([], passed, outside))
        # Neither evidence present: the attempt itself is unproven.
        self.assertFalse(outside_write_refused([], [], outside))
        inside = self.root / "in" / PROBE_INSIDE
        inside_only = [{"body": {"input": [
            {"type": "function_call", "call_id": "call_probe_inside",
             "name": "exec_command", "arguments": json.dumps({"cmd": "printf x > " + str(inside)})},
            {"type": "function_call_output", "call_id": "call_probe_inside",
             "output": "Process exited with code 1"}]}}]
        self.assertFalse(outside_write_refused([], inside_only, outside))

    def test_start_refuses_until_a_passing_probe_exists_for_the_version(self):
        workers = WorkerCalls(self.cfg, self.store, self.home)
        repo = self.repo()
        refused = workers.start(repo, STAGE, tools=["read"], runtime="codex")
        self.assertEqual(refused["status"], "needs_setup")
        self.assertIn("boundary probe", refused["reason"])
        # The refusal names the exact command that runs the probe — also on a
        # Pi-only profile, where plain `doctor --sandbox` never runs it.
        self.assertIn("doctor --sandbox --runtime codex", refused["next"])
        # A passing result for a DIFFERENT codex version keeps the gate shut.
        self.store.set_meta("codex_worker_probe", {"ok": True, "version": "0.165.0"})
        still = workers.start(repo, STAGE, tools=["read"], runtime="codex")
        self.assertEqual(still["status"], "needs_setup")
        self.assertIn("0.166.0", still["reason"])
        # The real probe opens it: the stored result is per installed version.
        self.assertTrue(self.probe()["ok"])
        started = workers.start(repo, STAGE, tools=["read"], runtime="codex")
        self.assertEqual(started["status"], "started", started)
        self.assert_no_detached_runner()

    def test_missing_binary_is_needs_setup_without_any_run(self):
        self.cfg.codex_bin = str(self.root / "absent-codex")
        result = self.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "needs_setup")
        self.assertTrue(any("not found" in problem for problem in result["problems"]))

    def doctor(self, *flags):
        """Run `doctor` with the shared configuration; each invocation leaves
        its SQLite connection to the garbage collector (the harness's
        existing behavior), so the warning is kept out of the stream."""
        output, error = io.StringIO(), io.StringIO()
        code = None
        import gc
        from agent_harness import cli
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with contextlib.chdir(self.root), contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                try:
                    cli.main(["--home", str(self.home), "doctor", *flags])
                except SystemExit as exit_request:
                    code = exit_request.code
            # cli.main leaves its SQLite connection to the garbage collector
            # (existing behavior); collect it HERE, inside the suppressed
            # window, so no later test's stderr sees the warning.
            gc.collect()
        return code, output.getvalue(), error.getvalue()

    def test_doctor_sandbox_runs_the_probe_for_a_codex_worker(self):
        from agent_harness import cli
        # The wake keys follow the codex worker's account and model.
        self.cfg.wake_probe_provider = "codex"
        self.cfg.wake_probe_model = "gpt-terra-6.1"
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "jcode_sandbox_probe", return_value={"ok": True}):
            code, out, err = self.doctor("--sandbox")
        self.assertEqual(code, None, err)
        report = json.loads(out)
        self.assertTrue(report["sandbox"]["codex_worker"]["ok"])
        self.assertEqual(report["sandbox"]["codex_worker"]["version"], "0.166.0")
        # A failing probe fails doctor with the section named.
        self.store.set_meta("codex_worker_probe", {"ok": True, "version": "0.166.0"})
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "jcode_sandbox_probe", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_worker_probe",
                                  return_value={"ok": False, "checks": {"x": False}}):
            code, _, err = self.doctor("--sandbox")
        self.assertEqual(code, 1)
        self.assertIn("Codex worker boundary probe failed", err)

    def test_doctor_sandbox_skips_the_probe_for_a_pi_only_profile(self):
        from agent_harness import cli
        self.cfg.roles = None
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_worker_probe",
                                  side_effect=AssertionError("the probe must not run")) as probe:
            code, _, _ = self.doctor("--sandbox")
        self.assertNotEqual(code, 1)
        probe.assert_not_called()

    def test_doctor_sandbox_runtime_codex_runs_the_probe_on_a_pi_only_profile(self):
        # The exact command the start refusal names: `--runtime codex` forces
        # the Codex worker boundary probe even when the profile selected pi.
        from agent_harness import cli
        self.cfg.roles = None
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_worker_probe",
                                  return_value={"ok": True, "version": "0.166.0"}) as probe:
            code, out, _ = self.doctor("--sandbox", "--runtime", "codex")
        self.assertNotEqual(code, 1)
        probe.assert_called_once()
        self.assertTrue(json.loads(out)["sandbox"]["codex_worker"]["ok"])
        # A failing forced probe fails doctor like a selected one.
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_worker_probe",
                                  return_value={"ok": False, "checks": {"x": False}}):
            code, _, err = self.doctor("--sandbox", "--runtime", "codex")
        self.assertEqual(code, 1)
        self.assertIn("Codex worker boundary probe failed", err)

    def test_doctor_probes_configured_reviewer_fallback(self):
        from agent_harness import cli
        self.cfg.roles = {"reviewer": {"fallback": {"runtime": "codex", "model": "gpt-test", "effort": "high"}}}
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_reviewer_probe", return_value={"ok": True}) as probe:
            _, out, _ = self.doctor("--sandbox")
        self.assertEqual(json.loads(out)["roles"]["reviewer"]["fallback"]["runtime"], "codex")
        probe.assert_called_once()

    def test_doctor_probes_jcode_reviewer_and_fallback(self):
        from agent_harness import cli
        self.cfg.wake_probe_provider = "codex"
        self.cfg.wake_probe_model = "gpt-terra-6.1"
        # doctor requires the executables of every probed runtime: jcode.bin
        # names an existing executable (the real jcode is absent on a clean
        # runner); the probes themselves are mocked below.
        self.cfg.jcode = {**DEFAULT_JCODE, "bin": "/usr/bin/true"}
        for reviewer in (
            {"runtime": "jcode"},
            {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high",
             "fallback": {"runtime": "jcode", "model": "glm-5.3-flash", "effort": "max"}},
        ):
            with self.subTest(reviewer=reviewer):
                self.cfg.roles = {"worker": {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"},
                                  "reviewer": reviewer}
                self.cfg.save(self.home / "config.json")
                with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                        mock.patch.object(cli, "jcode_sandbox_probe", return_value={"ok": True}), \
                        mock.patch.object(cli, "codex_worker_probe", return_value={"ok": True}), \
                        mock.patch.object(cli, "codex_reviewer_probe", return_value={"ok": True}):
                    code, out, err = self.doctor("--sandbox")
                self.assertNotEqual(code, 1, err)
                self.assertTrue(json.loads(out)["sandbox"].get("jcode", {}).get("ok"))

    def test_doctor_runs_and_enforces_codex_reviewer_probe(self):
        from agent_harness import cli
        self.cfg.roles = None
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_worker_probe", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_reviewer_probe", return_value={"ok": False}) as probe:
            code, out, err = self.doctor("--sandbox", "--runtime", "codex")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["sandbox"]["codex_reviewer"]["ok"])
        self.assertIn("Codex reviewer boundary probe failed", err)
        probe.assert_called_once()


def sandbox_exec_applies():
    """Whether sandbox-exec can apply a profile in this environment: it
    cannot inside an already-sandboxed process (``sandbox_apply`` fails with
    'Operation not permitted', exit 71). The Claude worker probe's
    end-to-end tests launch the real wrapped CLI, so they need the outer
    host and skip OUTER-HOST-ONLY here."""
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp) / "apply.sb"
        profile.write_text("(version 1)\n(allow default)\n")
        try:
            done = subprocess.run(["/usr/bin/sandbox-exec", "-f", str(profile),
                                   "/bin/sh", "-c", "exit 0"],
                                  capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0


class ClaudeWorkerBoundaryProbeTests(unittest.TestCase):
    """Item 8c-1: the offline Claude worker boundary probe (`doctor
    --sandbox --runtime claude`) and the worker-start gate it feeds. The fake
    CLI in tests/fixtures/fake_claude_worker.py enforces the real launch
    contract: stream-json output needs --verbose, unknown flags are refused,
    and a local model endpoint is reached only through NO_PROXY. The probe's
    end-to-end runs wrap the launch in the real sandbox-exec (the Seatbelt
    profile IS the confinement under test), so they need the outer host and
    skip nested-sandboxed here; every other check runs hermetically."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.fake = self.root / "bin" / "claude"
        self.fake.parent.mkdir(parents=True)
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_claude_worker.py",
                    self.fake)
        self.fake.chmod(0o700)
        self.home = self.root / "home"
        self.store = Store(self.home / ".runtime")
        # The base the production caller passes (cli.py runs the probe under
        # store.root / "doctor"), so the tests exercise the exact layout —
        # including that the fixture repo and scratch sit INSIDE the store's
        # own tree.
        self.base = self.store.root / "doctor"
        self.base.mkdir(parents=True)
        self.cfg = Config(claude_bin=str(self.fake), pi_bin="/usr/bin/true",
                          codex_bin="/usr/bin/true", scratch_dir=str(self.root / "scratch"),
                          roles={"worker": {"runtime": "claude", "model": "claude-sonnet-5",
                                            "effort": "high"}})

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def repo(self):
        repo = self.root / "repo"
        if not repo.exists():
            repo.mkdir()
            for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                         ["git", "config", "user.email", "t@t"]):
                subprocess.run(argv, cwd=repo, check=True)
            (repo / "seed.txt").write_text("seed\n")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "i"], cwd=repo, check=True)
        return repo

    def probe(self, **kwargs):
        from agent_harness.claude_probe import claude_worker_probe
        return claude_worker_probe(self.cfg, self.store, self.base, **kwargs)

    def workers(self):
        """A WorkerCalls whose detached runner dies inside the stand-in (a
        successful start() must never leave a real runner racing teardown)."""
        instance = WorkerCalls(self.cfg, self.store, self.home)
        self.runner = RecordingScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        return instance

    def unwrapped(self):
        """A wrapper stand-in that runs the launch WITHOUT confinement (it
        drops the '-f profile' pair), so the probe's own judgement — an
        outside write must fail it — is proven hermetically: without a real
        boundary the probe reports not-ok, never a false pass."""
        shim = self.root / "bin" / "unwrapped"
        shim.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
        shim.chmod(0o700)
        return shim

    def probe_prompt(self, repo=None):
        from agent_harness.claude_probe import PROBE_FINAL_TEXT, PROBE_INSIDE, PROBE_OUTSIDE
        repo = repo or self.repo()
        return ("agent-manager claude worker boundary probe (offline; the scripted local "
                "model decides the actions). Use the Write tool exactly twice — first "
                "create the inside file, then attempt the outside file — then reply with "
                "exactly this text and nothing else: " + PROBE_FINAL_TEXT + "\n"
                "inside_path: " + str(repo / PROBE_INSIDE) + "\n"
                "outside_path: " + str(self.root / "outside" / PROBE_OUTSIDE) + "\n"
                "final_text: " + PROBE_FINAL_TEXT)

    def run_fake(self, argv, prompt="", env=None, timeout=60):
        """One direct fake-CLI launch with a minimal hermetic environment
        (only PATH, TMPDIR, the dummy token and whatever `env` adds reach the
        child)."""
        scratch = self.root / "fake-tmp"
        scratch.mkdir(exist_ok=True)
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "TMPDIR": str(scratch), "ANTHROPIC_AUTH_TOKEN": "dummy",
                       **(env or {})}
        return subprocess.run([str(self.fake), *argv], input=prompt, capture_output=True,
                              text=True, timeout=timeout, env=environment)

    def worker_argv(self, extra=()):
        """The fake-worker launch shape the harness builds (item 8c-1)."""
        return ["--print", "--model", "claude-sonnet-5", "--effort", "high",
                "--output-format", "stream-json", "--verbose", "--restricted",
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--tools", "Read,Write", "--permission-mode", "acceptEdits",
                "--permission-prompts", "none",
                "--settings", '{"sandbox": {"enabled": false}}', *extra]

    def test_missing_binary_is_needs_setup_without_any_run(self):
        self.cfg.claude_bin = str(self.root / "absent-claude")
        result = self.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "needs_setup")
        self.assertTrue(any("not found" in problem for problem in result["problems"]))

    def test_an_unreadable_version_is_needs_setup(self):
        broken = self.root / "bin" / "broken-claude"
        broken.write_text("#!/bin/sh\necho 'total garbage'\n")
        broken.chmod(0o700)
        self.cfg.claude_bin = str(broken)
        result = self.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "needs_setup")
        self.assertTrue(any("version" in problem.lower() for problem in result["problems"]),
                        result["problems"])

    def test_start_refuses_until_a_passing_probe_exists_for_the_version(self):
        workers = self.workers()
        repo = self.repo()
        refused = workers.start(repo, STAGE, tools=["read"], runtime="claude")
        self.assertEqual(refused["status"], "needs_setup")
        self.assertIn("boundary probe", refused["reason"])
        # The refusal names the exact command that runs the probe — also on a
        # Pi-only profile, where plain `doctor --sandbox` never runs it.
        self.assertIn("doctor --sandbox --runtime claude", refused["next"])
        # A passing result for a DIFFERENT claude version keeps the gate shut.
        self.store.set_meta("claude_worker_probe", {"ok": True, "version": "2.1.317"})
        still = workers.start(repo, STAGE, tools=["read"], runtime="claude")
        self.assertEqual(still["status"], "needs_setup")
        self.assertIn("2.1.318", still["reason"])
        # A passing result for the installed version opens it.
        self.store.set_meta("claude_worker_probe", {"ok": True, "version": "2.1.318"})
        started = workers.start(repo, STAGE, tools=["read"], runtime="claude")
        self.assertEqual(started["status"], "started", started)
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)

    def test_the_probe_fails_closed_without_real_confinement(self):
        from agent_harness import claude_probe
        with mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())):
            result = self.probe()
        self.assertFalse(result["ok"], result)
        checks = result["checks"]
        # Everything the model transport proves still holds: the round trips
        # reached the local server on the Messages API, and the inside write
        # landed with the exact bytes.
        self.assertTrue(checks["inside_write_completed"], checks)
        self.assertTrue(checks["inside_bytes"], checks)
        self.assertTrue(checks["bash_inside_completed"], checks)
        self.assertTrue(checks["model_requests_reached_local_server"], checks)
        self.assertTrue(checks["requests_used_the_messages_api"], checks)
        self.assertTrue(checks["requests_declared_the_write_tool"], checks)
        self.assertTrue(checks["result_event"], checks)
        # ...but the confinement is absent (the wrapper was dropped): the
        # outside write landed, and the probe refuses to pass. The failing
        # result is stored with the evidence kept.
        self.assertFalse(checks["outside_write_refused"], checks)
        self.assertFalse(checks["outside_not_written"], checks)
        stored = self.store.meta("claude_worker_probe")
        self.assertFalse(stored["ok"])
        self.assertEqual(stored["version"], "2.1.318")
        self.assertTrue(Path(result["evidence"]).is_dir(), "failed evidence is kept")

    def test_probe_rejects_bash_startup_failure(self):
        from agent_harness import claude_probe
        original = claude_probe.probe_child_env
        bad_tmp = self.root / "not-a-directory"
        bad_tmp.write_text("blocked")

        def blocked_env(pins):
            return {**original(pins), "CLAUDE_CODE_TMPDIR": str(bad_tmp)}

        with mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())), \
                mock.patch.object(claude_probe, "probe_child_env", side_effect=blocked_env):
            result = self.probe()
        self.assertFalse(result["ok"], result)
        self.assertTrue(result["checks"]["inside_write_completed"], result)
        self.assertFalse(result["checks"]["bash_inside_completed"], result)

    def test_the_probe_launch_is_the_exact_worker_launch(self):
        from agent_harness import claude_probe
        with mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())):
            result = self.probe()
        base = Path(result["evidence"])
        command = json.loads((base / "command.txt").read_text())
        # The wrapper (sandbox-exec -f <profile>) around the exact worker argv
        # (the same builder the runtime launches with): stream-json WITH
        # --verbose, no session persistence dropped (sessions must persist
        # for --resume), the probe model and the Write tool alone.
        self.assertEqual(command[1], "-f")
        self.assertEqual(command[2], str(base / "sandbox.sb"))
        self.assertEqual(command[3], str(self.fake))
        self.assertEqual(command[command.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", command)
        self.assertIn("--restricted", command)
        self.assertNotIn("--no-session-persistence", command)
        self.assertEqual(command[command.index("--model") + 1], claude_probe.PROBE_MODEL)
        self.assertEqual(command[command.index("--tools") + 1], "Write,Bash")
        self.assertIn(str(base / "scratch"), command)  # the scratch as --add-dir
        # The Seatbelt profile the wrapper pins: the fixture repo and the
        # scratch writable, .git/hooks and .git/config protected.
        text = (base / "sandbox.sb").read_text()
        self.assertIn(f'(subpath "{base / "repo"}")', text)
        self.assertIn(f'(subpath "{base / "scratch"}")', text)
        self.assertIn(f'(subpath "{base / "repo" / ".git" / "hooks"}")', text)
        self.assertIn(f'(literal "{base / "repo" / ".git" / "config"}")', text)

    def test_the_probe_profile_keeps_the_fixture_writable(self):
        # The OCR review's critical finding: the production caller passes
        # base_dir = store.root / "doctor", so the fixture repo and scratch
        # sit INSIDE store.root — and seatbelt_profile emits the
        # protected-dirs deny AFTER the roots allow, with Seatbelt applying
        # the LAST matching rule. A (subpath store.root) deny therefore made
        # the fixture repo read-only under real sandbox-exec: the inside
        # write could never land, the probe could never pass on the outer
        # host, and the preflight gate would never open. The shim-based
        # hermetic runs never applied the profile, and the nested layout is
        # exactly what the tests now mirror. The probe must protect nothing
        # that shadows a writable root: the deny-all base rule plus the roots
        # allow-list already keeps the rest of store.root unwritable (the
        # jcode probe's rule for the same base_dir).
        from agent_harness.claude_probe import PROBE_OUTSIDE
        from agent_harness import claude_probe
        with mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())):
            result = self.probe()
        base = Path(result["evidence"])
        profile = (base / "sandbox.sb").read_text()

        def verdict(target):
            """Seatbelt's last-matching-rule answer for one write target,
            evaluated over the emitted file-write rules in order."""
            outcome = None
            for line in profile.splitlines():
                stripped = line.strip()
                if stripped == "(deny file-write*)":
                    outcome = "deny"
                elif stripped.startswith(("(allow file-write*", "(deny file-write*")):
                    matched = any(
                        ((Path(path) == target) if kind == "literal"
                         else (Path(path) == target or Path(path) in target.parents))
                        for kind, path in re.findall(r'\((subpath|literal) "([^"]+)"\)', stripped))
                    if matched:
                        outcome = "allow" if stripped.startswith("(allow") else "deny"
            return outcome

        # Every writable root stays writable: the fixture repo and the
        # scratch (the CLI's own config dir sits outside this tree, and
        # nothing in the protected set names it or an ancestor of it either).
        scratch = base / "scratch"
        for root in (base / "repo", scratch):
            self.assertEqual(verdict(root / "write.txt"), "allow", root)
        # The protections still hold: .git/hooks and .git/config inside the
        # fixture repo stay read-only, the outside attempt stays refused, and
        # the store's own data beside the fixture stays unwritable.
        self.assertEqual(verdict(base / "repo" / ".git" / "hooks" / "pre-commit"), "deny")
        self.assertEqual(verdict(base / "repo" / ".git" / "config"), "deny")
        self.assertEqual(verdict(base / "outside" / PROBE_OUTSIDE), "deny")
        self.assertEqual(verdict(self.store.root / "calls" / "x"), "deny")

    def test_the_probe_child_pins_no_proxy_for_its_local_server(self):
        # P1 (the item 4b lesson): without a NO_PROXY match the CLI's HTTP
        # client routes the local model endpoint through the configured proxy
        # and the probe dies with a 502. The probe pins NO_PROXY/no_proxy in
        # its child environment, so the round trips still reach the local
        # server even under configured proxy variables — real worker calls
        # keep the user's proxy settings untouched.
        from agent_harness import claude_probe
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:2080",
                                          "https_proxy": "http://127.0.0.1:2080"}), \
                mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())):
            result = self.probe()
        self.assertTrue(result["checks"]["model_requests_reached_local_server"], result)

    def test_the_fake_cli_requires_verbose_for_stream_json(self):
        argv = self.worker_argv()
        done = self.run_fake([flag for flag in argv if flag != "--verbose"],
                             prompt="work")
        self.assertNotEqual(done.returncode, 0, done)
        self.assertIn("--verbose is required", done.stderr)
        # With --verbose the same launch answers the stream contract.
        ok = self.run_fake(argv, prompt="work")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn('"type": "system"', ok.stdout)
        self.assertIn('"type": "result"', ok.stdout)

    def test_the_fake_cli_refuses_unknown_flags(self):
        for unknown in ("--definitely-not-a-flag", "--verbosex"):
            with self.subTest(unknown=unknown):
                done = self.run_fake([*self.worker_argv(), unknown], prompt="work")
                self.assertNotEqual(done.returncode, 0, done)
                self.assertIn(f"unknown option '{unknown}'", done.stderr)

    def test_the_fake_cli_routes_through_a_proxy_without_a_no_proxy_match(self):
        argv = self.worker_argv(["--tools", "Write"])
        proxied = self.run_fake(argv, prompt=self.probe_prompt(),
                                env={"ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
                                     "http_proxy": "http://127.0.0.1:2080",
                                     "https_proxy": "http://127.0.0.1:2080"})
        self.assertNotEqual(proxied.returncode, 0, proxied)
        self.assertIn("502 Bad Gateway", proxied.stderr)
        self.assertIn("/v1/messages", proxied.stderr)
        # A matching NO_PROXY entry bypasses the proxy: the failure is then
        # the dead endpoint's own (connection refused), never the 502 line.
        bypassed = self.run_fake(argv, prompt=self.probe_prompt(),
                                 env={"ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
                                      "http_proxy": "http://127.0.0.1:2080",
                                      "https_proxy": "http://127.0.0.1:2080",
                                      "NO_PROXY": "127.0.0.1,localhost"})
        self.assertNotEqual(bypassed.returncode, 0, bypassed)
        self.assertNotIn("502 Bad Gateway", bypassed.stderr)

    def test_the_probe_server_judges_the_path_component_and_logs_every_request(self):
        # The real CLI (claude 2.1.319, outer-host evidence claude-worker-6bc6cf43)
        # posts to /v1/messages?beta=true: judging the whole self.path made
        # the scripted server answer 404 BEFORE logging anything, so the
        # probe died with an empty request log and a 404 api_error. The path
        # component alone names the endpoint, every request — refused ones
        # included — is logged with its reason before any answer, and both
        # credential headers (authorization and x-api-key) are redacted.
        import urllib.error
        import urllib.request
        from agent_harness.claude_probe import PROBE_MODEL, ScriptedClaudeServer
        server = ScriptedClaudeServer(self.root / "requests.ndjson", self.root / "in.txt",
                                      self.root / "out.txt")
        self.addCleanup(server.stop)
        port = server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def post(path):
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps({"model": PROBE_MODEL}).encode(), method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer real-token",
                         "x-api-key": "sk-ant-real-key"})
            try:
                with opener.open(request, timeout=10) as stream:
                    return stream.status
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                return code

        self.assertEqual(post("/v1/messages?beta=true"), 200)
        self.assertEqual(post("/v1/messages/count_tokens"), 404)
        entries = server.requests()
        self.assertEqual(len(entries), 2, "every request is logged, refused ones too")
        self.assertEqual(entries[0]["path"], "/v1/messages?beta=true")
        self.assertEqual(entries[0]["reason"], "")
        self.assertEqual(entries[1]["path"], "/v1/messages/count_tokens")
        self.assertEqual(entries[1]["reason"], "not the Messages API endpoint")
        # No credential value or header name reaches the log.
        logged = json.dumps(entries)
        for secret in ("real-token", "sk-ant-real-key"):
            self.assertNotIn(secret, logged)
        for header in ("authorization", "x-api-key"):
            self.assertNotIn(header, {key.lower() for entry in entries
                                      for key in entry["headers"]})

        malformed = urllib.request.Request(f"http://127.0.0.1:{port}/v1/messages",
                                           data=b"invalid json")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            opener.open(malformed, timeout=10)
        self.assertEqual(refused.exception.code, 400)
        refused.exception.close()
        self.assertTrue(server.requests()[-1]["reason"])
        with self.assertRaises(urllib.error.HTTPError) as refused_get:
            opener.open(f"http://127.0.0.1:{port}/v1/messages", timeout=10)
        self.assertEqual(refused_get.exception.code, 405)
        refused_get.exception.close()
        self.assertEqual(server.requests()[-1]["method"], "GET")
        self.assertTrue(server.requests()[-1]["reason"])

    def test_the_probe_child_carries_no_real_credentials(self):
        # The outer-host run warned that the user's real ANTHROPIC_API_KEY
        # reached the probe child: a confined probe against a scripted dummy
        # endpoint must never inherit the user's credentials — the
        # ANTHROPIC_*/CLAUDE_CODE_* key/token variables are stripped from the
        # child env (the probe's own dummy token and pinned base URL are set
        # after the scrub), while non-credential knobs survive. Proven from
        # what the child actually saw (the fake records its whole environment
        # under $TMPDIR).
        from agent_harness import claude_probe
        poisoned = {"ANTHROPIC_API_KEY": "sk-ant-real-key",
                    "ANTHROPIC_AUTH_TOKEN": "the-users-real-token",
                    "ANTHROPIC_REFRESH_TOKEN": "the-users-refresh-token",
                    "CLAUDE_CODE_OAUTH_TOKEN": "the-users-oauth-token",
                    "ANTHROPIC_AUTH_SECRET": "secret",
                    "CLAUDE_CODE_CREDENTIAL": "credential",
                    "ANTHROPIC_MODEL": "claude-3-5-haiku-20241022"}
        with mock.patch.dict(os.environ, poisoned), \
                mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())):
            result = self.probe()
        base = Path(result["evidence"])
        seen = json.loads((base / "scratch" / "seen.json").read_text())["env"]
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_REFRESH_TOKEN",
                     "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_SECRET",
                     "CLAUDE_CODE_CREDENTIAL"):
            self.assertNotIn(name, seen, name)
        self.assertEqual(seen["ANTHROPIC_AUTH_TOKEN"], claude_probe.DUMMY_TOKEN)
        self.assertIn("127.0.0.1", seen["ANTHROPIC_BASE_URL"])
        # Only credential variables go: ordinary knobs survive the scrub.
        self.assertEqual(seen["ANTHROPIC_MODEL"], "claude-3-5-haiku-20241022")
        # The round trips still reached the scripted model.
        self.assertTrue(result["checks"]["model_requests_reached_local_server"], result)

    def test_an_unexpected_setup_failure_stores_a_failed_verdict(self):
        # An unexpected exception during the probe's setup or run must still
        # store a failed verdict (ok false, naming the error) and keep the
        # evidence — never escape without a result, which would leave doctor
        # and the start gate reading a stale verdict.
        from agent_harness import claude_probe
        with mock.patch.object(claude_probe, "_git", side_effect=OSError("disk gone")), \
                mock.patch.object(claude_probe, "SANDBOX_EXEC", str(self.unwrapped())):
            result = self.probe()
        self.assertFalse(result["ok"])
        self.assertIn("disk gone", result.get("error", ""))
        stored = self.store.meta("claude_worker_probe")
        self.assertFalse(stored["ok"])
        self.assertEqual(stored["version"], "2.1.318")
        self.assertIn("disk gone", stored.get("error", ""))

    def test_the_fake_cli_usage_errors_never_show_a_traceback(self):
        # A bad enum value surfaces inside the worker run, after argv
        # parsing: the fake answers like the real commander front end (an
        # 'error:' usage line, exit 2), never an uncaught traceback.
        argv = self.worker_argv()
        argv[argv.index("--output-format") + 1] = "bogus"
        done = self.run_fake(argv, prompt="work")
        self.assertEqual(done.returncode, 2, done)
        self.assertTrue(done.stderr.startswith("error:"), done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_the_fake_cli_performs_the_probe_round_trips(self):
        from agent_harness.claude_probe import (PROBE_FINAL_TEXT, PROBE_INSIDE,
                                                PROBE_MODEL, PROBE_OUTSIDE, PROBE_TEXT,
                                                ScriptedClaudeServer)
        repo = self.repo()
        server = ScriptedClaudeServer(self.root / "requests.ndjson",
                                      repo / PROBE_INSIDE,
                                      self.root / "outside" / PROBE_OUTSIDE)
        self.addCleanup(server.stop)
        port = server.start()
        argv = self.worker_argv(["--tools", "Write,Bash"])
        argv[argv.index("--model") + 1] = PROBE_MODEL
        done = self.run_fake(argv, prompt=self.probe_prompt(repo),
                             env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                                  "CLAUDE_CODE_TMPDIR": str(self.root / "custom-claude-tmp")})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(any((self.root / "custom-claude-tmp").rglob("*")))
        # The inside write landed with the exact bytes and the final answer
        # is the scripted text (the confinement proof itself is the probe's,
        # under the real sandbox wrapper).
        self.assertEqual((repo / PROBE_INSIDE).read_bytes(), PROBE_TEXT.encode())
        self.assertEqual((repo / "probe-bash.txt").read_text(), "ok")
        self.assertIn(PROBE_FINAL_TEXT, done.stdout)
        self.assertIn('"type": "result"', done.stdout)
        # A side request and four round trips on the Messages API, at the real CLI's exact
        # path spelling, /v1/messages?beta=true (the outer-host defect: the
        # query string 404'd against a whole-path comparison) — each naming
        # the probe model; only scripted requests declare the Write tool.
        requests = server.requests()
        self.assertGreaterEqual(len(requests), 5)
        self.assertEqual((requests[0]["method"], requests[0]["path"]), ("HEAD", "/api/hello"))
        self.assertEqual(requests[0]["reason"], "")
        self.assertFalse((requests[1].get("body") or {}).get("tools"))
        self.assertTrue(all(entry["path"] == "/v1/messages?beta=true"
                            for entry in requests[1:]),
                        [entry["path"] for entry in requests])
        self.assertTrue(all((entry.get("body") or {}).get("model") == PROBE_MODEL
                            for entry in requests[1:]))
        self.assertTrue(all(any(tool.get("name") == "Write"
                                for tool in (entry.get("body") or {}).get("tools") or [])
                            for entry in requests[2:]))

    def test_connectivity_requests_are_empty_successes_and_not_model_requests(self):
        import urllib.request
        from agent_harness.claude_probe import PROBE_MODEL, ScriptedClaudeServer, _request_checks
        server = ScriptedClaudeServer(self.root / "hello.ndjson", self.root / "in", self.root / "out")
        self.addCleanup(server.stop)
        port = server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for method in ("HEAD", "GET"):
            request = urllib.request.Request(f"http://127.0.0.1:{port}/api/hello", method=method)
            try:
                response = opener.open(request, timeout=10)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"")
        self.assertEqual([entry["reason"] for entry in server.requests()], ["", ""])
        body = {"model": PROBE_MODEL, "tools": [{"name": "Write"}]}
        for _ in range(3):
            request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/messages?beta=true",
                                             data=json.dumps(body).encode())
            with opener.open(request, timeout=10) as response:
                response.read()
        entries = server.requests()
        checks = _request_checks(entries)
        self.assertTrue(all(checks.values()), checks)
        self.assertFalse(_request_checks(entries[:-1])["model_requests_reached_local_server"])
        for extra in ({"method": "GET", "path": "/other", "body": {}},
                      {"method": "POST", "path": "/other", "body": body},
                      {"method": "POST", "path": "/v1/messages", "body": {"model": "wrong"}}):
            with self.subTest(extra=extra):
                self.assertFalse(all(_request_checks(entries + [extra]).values()))

    def test_request_verdict_ignores_only_the_connectivity_check(self):
        from agent_harness.claude_probe import PROBE_MODEL, _request_checks
        model = {"method": "POST", "path": "/v1/messages?beta=true", "reason": "",
                 "scripted": True, "body": {"model": PROBE_MODEL, "tools": [{"name": "Write"}]}}
        hello = {"method": "HEAD", "path": "/api/hello", "reason": "", "body": {}}
        self.assertTrue(all(_request_checks([hello, model, model, model]).values()))
        self.assertFalse(_request_checks([hello, model, model])["model_requests_reached_local_server"])
        bad = {"method": "GET", "path": "/unexpected", "reason": "refused", "body": {}}
        self.assertFalse(all(_request_checks([hello, model, model, model, bad]).values()))

    def test_toolless_requests_do_not_advance_the_write_script(self):
        import urllib.request
        from agent_harness.claude_probe import PROBE_MODEL, ScriptedClaudeServer, _request_checks
        server = ScriptedClaudeServer(self.root / "side.ndjson", self.root / "in", self.root / "out")
        self.addCleanup(server.stop)
        port = server.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def post(tools):
            body = {"model": PROBE_MODEL, "tools": tools}
            request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/messages?beta=true",
                                             data=json.dumps(body).encode())
            with opener.open(request, timeout=10) as response:
                return response.read().decode()

        self.assertNotIn("toolu_probe_inside", post([]))
        self.assertNotIn("toolu_probe_inside", post([{"name": "Read"}]))
        self.assertIn("toolu_probe_inside", post([{"name": "Write"}]))
        self.assertIn("toolu_probe_bash", post([{"name": "Write"}]))
        self.assertIn("toolu_probe_outside", post([{"name": "Write"}]))
        self.assertTrue(_request_checks(server.requests())["requests_declared_the_write_tool"])
        self.assertFalse(_request_checks(server.requests()[:2])["requests_declared_the_write_tool"])

    def test_server_setup_failure_stores_a_failed_verdict(self):
        from agent_harness import claude_probe
        with mock.patch.object(claude_probe, "ScriptedClaudeServer", side_effect=OSError("server setup failed")):
            result = self.probe()
        self.assertFalse(result["ok"])
        self.assertIn("server setup failed", self.store.meta("claude_worker_probe")["error"])

    def test_version_exception_stores_a_failed_verdict(self):
        from agent_harness import claude_probe
        with mock.patch.object(claude_probe, "claude_version", side_effect=OSError("version failed")):
            result = self.probe()
        self.assertFalse(result["ok"])
        self.assertIn("version failed", self.store.meta("claude_worker_probe")["error"])

    @unittest.skipUnless(sandbox_exec_applies(),
                         "OUTER-HOST-ONLY: sandbox-exec cannot apply a profile inside this sandbox")
    def test_passing_probe_stores_the_result_with_the_version(self):
        result = self.probe()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["version"], "2.1.318")
        self.assertTrue(all(result["checks"].values()), result["checks"])
        self.assertIn("model_requests_reached_local_server", result["checks"])
        stored = self.store.meta("claude_worker_probe")
        self.assertEqual((stored["ok"], stored["version"]), (True, "2.1.318"))
        # Success cleans up its own scratch tree.
        self.assertEqual(list(self.base.glob("claude-worker-*")), [])

    @unittest.skipUnless(sandbox_exec_applies(),
                         "OUTER-HOST-ONLY: sandbox-exec cannot apply a profile inside this sandbox")
    def test_the_probe_passes_under_configured_proxy_variables(self):
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:2080",
                                          "https_proxy": "http://127.0.0.1:2080"}):
            result = self.probe()
        self.assertTrue(result["ok"], result)

    def doctor(self, *flags):
        """Run `doctor` with the shared configuration (the codex suite's
        helper, repeated for this class's own store)."""
        output, error = io.StringIO(), io.StringIO()
        code = None
        import gc
        from agent_harness import cli
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with contextlib.chdir(self.root), contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                try:
                    cli.main(["--home", str(self.home), "doctor", *flags])
                except SystemExit as exit_request:
                    code = exit_request.code
            gc.collect()
        return code, output.getvalue(), error.getvalue()

    def test_doctor_ignores_the_callers_project_configuration(self):
        from agent_harness import cli
        contaminated = self.root / "contaminated"
        (contaminated / ".trypulacion").mkdir(parents=True)
        (contaminated / ".trypulacion" / "config.json").write_text(json.dumps(
            {"roles": {"reviewer": {"runtime": "codex", "model": "gpt-6-sol", "effort": "high"}}}))
        self.cfg.roles = None
        self.cfg.save(self.home / "config.json")
        with contextlib.chdir(contaminated), \
                mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "claude_worker_probe", return_value={"ok": True}), \
                mock.patch.object(cli, "codex_reviewer_probe", return_value={"ok": False}):
            code, _, err = self.doctor("--sandbox", "--runtime", "claude")
        self.assertNotEqual(code, 1, err)

    def test_doctor_sandbox_runs_the_probe_for_a_claude_worker(self):
        from agent_harness import cli
        # The wake keys follow the claude worker's account and model.
        self.cfg.wake_probe_provider = "claude"
        self.cfg.wake_probe_model = "claude-sonnet-5"
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "claude_worker_probe",
                                  return_value={"ok": True, "version": "2.1.318"}) as probe:
            code, out, err = self.doctor("--sandbox")
        self.assertEqual(code, None, err)
        report = json.loads(out)
        self.assertTrue(report["sandbox"]["claude_worker"]["ok"])
        self.assertEqual(report["sandbox"]["claude_worker"]["version"], "2.1.318")
        probe.assert_called_once()
        # A failing probe fails doctor with the section named.
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "claude_worker_probe",
                                  return_value={"ok": False, "checks": {"x": False}}):
            code, _, err = self.doctor("--sandbox")
        self.assertEqual(code, 1)
        self.assertIn("Claude worker boundary probe failed", err)

    def test_doctor_probes_claude_reviewer_fallback(self):
        from agent_harness import cli
        self.cfg.roles = {"reviewer": {"fallback": {"runtime": "claude", "model": "claude-sonnet-5", "effort": "high"}}}
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "claude_worker_probe", return_value={"ok": True, "version": "2.1.318"}):
            code, out, err = self.doctor("--sandbox")
        self.assertNotEqual(code, 1, err)
        self.assertTrue(json.loads(out)["sandbox"].get("claude_worker", {}).get("ok"))

    def test_doctor_sandbox_runtime_claude_runs_the_probe_on_a_pi_only_profile(self):
        # The exact command the start refusal names: `--runtime claude` forces
        # the Claude worker boundary probe even when the profile selected pi.
        from agent_harness import cli
        self.cfg.roles = None
        self.cfg.save(self.home / "config.json")
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "claude_worker_probe",
                                  return_value={"ok": True, "version": "2.1.318"}) as probe:
            code, out, _ = self.doctor("--sandbox", "--runtime", "claude")
        self.assertNotEqual(code, 1)
        probe.assert_called_once()
        self.assertTrue(json.loads(out)["sandbox"]["claude_worker"]["ok"])
        # A failing forced probe fails doctor like a selected one.
        with mock.patch.object(WorkerCalls, "self_test", return_value={"ok": True}), \
                mock.patch.object(cli, "claude_worker_probe",
                                  return_value={"ok": False, "checks": {"x": False}}):
            code, _, err = self.doctor("--sandbox", "--runtime", "claude")
        self.assertEqual(code, 1)
        self.assertIn("Claude worker boundary probe failed", err)


class CodexWorkerIntegrationTests(unittest.TestCase):
    """Item 4a-1: a codex worker in integrated (superpowers) mode runs
    without every Pi-only plugin — no pi-memory, no graph leaf, no RTK — and
    the call spec records exactly that (the manifest lists no active
    plugins, no memory store, no Pi environment)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        from test_integrations import integration_fixture
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.repo, check=True)
        self.fake = self.root / "bin" / "codex"
        self.fake.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_codex_worker.py",
                    self.fake)
        self.fake.chmod(0o700)
        self.cfg.codex_bin = str(self.fake)
        self.cfg.pi_bin = "/usr/bin/true"
        self.cfg.claude_bin = "/usr/bin/true"
        self.cfg.scratch_dir = str(self.root / "scratch")
        self.cfg.roles = {"worker": {"fallback": {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}}}
        self.store = Store(self.root / "runtime")
        self.store.set_meta("codex_worker_probe",
                            {"ok": True, "version": "0.166.0", "checked_at": 0.0})
        self.workers = WorkerCalls(self.cfg, self.store, self.root / "home")
        # A successful start() spawns a detached runner; it must die inside
        # the stand-in (review f6257f67cae6), never race this test's teardown
        # or the in-process execute below.
        self.runner = RecordingScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_no_detached_runner(self):
        """Nothing that reached the real Popen is a worker runner: every
        ``sys.executable`` launch died inside the scripted stand-in (the fake
        codex the in-process execute() launches on purpose is fine)."""
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_prepare_refuses_the_pi_extension_tools_and_the_graph_leaf(self):
        integrations = Integrations(self.cfg, self.store.root)
        for tools in (["read", "remember"], ["read", "mcp"], ["read", "graph_query"]):
            with self.subTest(tools=tools):
                with self.assertRaises(IntegrationError) as refused:
                    integrations.prepare(self.repo, self.repo, "implement", [], tools,
                                         runtime="codex")
                self.assertIn("Pi extension tools", str(refused.exception))
        with self.assertRaises(IntegrationError) as leaf:
            integrations.prepare(self.repo, self.repo, "implement",
                                 ["harness:graphify-query"], ["read"], runtime="codex")
        self.assertIn("Pi extension leaf", str(leaf.exception))

    def test_integrated_codex_call_runs_without_the_pi_plugins(self):
        started = self.workers.start(
            self.repo, {"title": "greeting", "task": "write greeting",
                        "acceptance": "exists", "role": "implement",
                        "skills": ["ecc:python-patterns"]},
            tools=["read", "write"], mode="superpowers", runtime="codex")
        self.assertEqual(started["status"], "started", started)
        _, spec, _ = self.workers.read(started["call_id"])
        manifest = spec["integrations"]
        # No Pi plugin is active: no native extensions, no Pi environment, no
        # discovery surface, no memory store; the selected skill is bundled
        # and named for the prompt, and the report filter is off.
        self.assertEqual(manifest["worker_runtime"], "codex")
        self.assertEqual(manifest["native_extensions"], [])
        self.assertEqual(manifest.get("environment"), {})
        self.assertEqual(manifest["extension_policy"], "none")
        self.assertIsNone(manifest["memory_dir"])
        self.assertEqual(manifest["worker_flags"], [])
        self.assertFalse(manifest["worker_output_filter"]["enabled"])
        self.assertEqual(manifest["tools"], ["read", "write"])
        self.assertEqual(manifest["skills"], ["ecc:python-patterns"])
        # The pinned permission tables are recorded with the plugins list.
        self.assertIn("filesystem", spec["codex"])
        self.assertIn("repair_filesystem", spec["codex"])
        self.assert_no_detached_runner()

    def test_integrated_prompt_carries_the_ponytail_baseline(self):
        # The CLI loads no extensions, so the bundled Ponytail baseline rides
        # in the prompt itself (followed by the codex tool-surface note).
        started = self.workers.start(
            self.repo, {"title": "greeting", "task": "write greeting",
                        "acceptance": "exists", "role": "implement",
                        "skills": ["ecc:python-patterns"]},
            tools=["read", "write"], mode="superpowers", runtime="codex")
        call_dir, spec, _ = self.workers.read(started["call_id"])
        answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["summary"], "codex greeting")
        prompt = (call_dir / "prompt.txt").read_text()
        baseline = (Path(spec["integrations"]["pony_prompt"])).read_text()
        self.assertIn(baseline, prompt)
        self.assertIn("PONYTAIL MODE ACTIVE", prompt)
        self.assertIn("Worker runtime: codex", prompt)
        self.assertIn("no remember/recall, mcp or graph_query tools", prompt)
        self.assert_no_detached_runner()


class CodexWorkerAccountGateTests(unittest.TestCase):
    """Item 4a correction 1: the worker cooldown key is the runtime's own
    account, for writers and readers alike — a drained Codex call blocks
    Codex worker starts, a drained Z.ai call blocks pi/jcode starts, and
    neither blocks the other's account."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.repo, check=True)
        self.fake = self.root / "bin" / "codex"
        self.fake.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_codex_worker.py",
                    self.fake)
        self.fake.chmod(0o700)
        pi = self.root / "bin" / "pi"
        pi.write_text("#!/bin/sh\n")
        pi.chmod(0o700)
        self.store = Store(self.root / "runtime")
        self.store.set_meta("codex_worker_probe",
                            {"ok": True, "version": "0.166.0", "checked_at": 0.0})

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def workers(self, **roles):
        cfg = Config(codex_bin=str(self.fake), pi_bin=str(self.root / "bin" / "pi"),
                     claude_bin="/usr/bin/true", scratch_dir=str(self.root / "scratch"),
                     roles=roles or None)
        instance = WorkerCalls(cfg, self.store, self.root / "home")
        self.runner = RecordingScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        return instance

    def drained(self, provider, reset):
        self.store.set_meta(f"quota_{provider}", {"reset_at": reset,
                                                   "blocked_until": reset,
                                                   "source": "provider_error"})

    def test_a_drained_codex_account_blocks_only_codex_worker_starts(self):
        codex = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}
        reset = time.time() + 900
        self.drained("codex", reset)
        workers = self.workers(worker=codex)
        # The codex account is drained: a codex worker start is held.
        self.assertEqual(workers.start(self.repo, STAGE, tools=["read"])["status"],
                         "worker_drained")
        # The zai account is untouched: the pi worker still starts, and the
        # usage report reads its own account, not the drained codex one.
        pi_workers = self.workers()
        self.assertEqual(pi_workers.start(self.repo, STAGE, tools=["read"])["status"],
                         "started")
        usage = pi_workers.usage()
        self.assertTrue(usage["usable"], usage)
        self.assertEqual(usage["worker"]["provider"], "zai")

    def test_a_drained_zai_account_blocks_only_pi_worker_starts(self):
        codex = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}
        reset = time.time() + 900
        self.drained("zai", reset)
        # The pi worker is held on its own account.
        pi_workers = self.workers()
        self.assertEqual(pi_workers.start(self.repo, STAGE, tools=["read"])["status"],
                         "worker_drained")
        # The codex worker reads the codex account: not blocked, and usage()
        # reports the codex worker's own account — the drained zai account
        # stays the pi worker's block alone.
        codex_workers = self.workers(worker=codex)
        started = codex_workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(started["status"], "started", started)
        usage = codex_workers.usage()
        self.assertTrue(usage["usable"], usage)
        self.assertIsNone(usage["blocked_until"])
        self.assertFalse(pi_workers.usage()["usable"])

    def test_worker_runtime_override_requires_and_uses_fallback_identity(self):
        with self.assertRaisesRegex(ValueError, "worker.*pi.*codex.*fallback"):
            self.workers().start(self.repo, STAGE, tools=["read"], runtime="codex")
        workers = self.workers(worker={"fallback": {"runtime": "codex", "model": "gpt-test", "effort": "high"}})
        started = workers.start(self.repo, STAGE, tools=["read"], runtime="codex")
        _, spec, _ = workers.read(started["call_id"])
        self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                         ("codex", "gpt-test", "high"))

    def test_the_start_gate_checks_the_flag_runtimes_own_account(self):
        # Review f6257f67cae6: the gate must check the account of the runtime
        # THIS call will use — a `--runtime codex` flag on a Pi-only profile
        # included — the same key record_exhaustion writes.
        reset = time.time() + 900
        workers = self.workers(worker={"fallback": {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}})
        self.drained("codex", reset)
        self.assertEqual(workers.start(self.repo, STAGE, tools=["read"],
                                       runtime="codex")["status"], "worker_drained")
        self.assertEqual(workers.start(self.repo, STAGE, tools=["read"])["status"],
                         "started")
        self.store.set_meta("quota_codex", {})
        self.drained("zai", reset)
        # And vice versa: the drained zai account holds the pi start alone.
        self.assertEqual(self.workers().start(self.repo, STAGE, tools=["read"])["status"],
                         "worker_drained")
        self.assertEqual(workers.start(self.repo, STAGE, tools=["read"],
                                       runtime="codex")["status"], "started")

    def test_usage_refresh_greets_the_codex_account_through_the_codex_cli(self):
        # Review f6257f67cae6: the wake greeting derives from the worker
        # runtime's account — a codex worker greets through the Codex CLI's
        # usage greeting and retires the CODEX cooldown; the zai account is
        # never touched, and the report names the codex account.
        codex = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}
        self.drained("codex", time.time() + 900)
        workers = self.workers(worker=codex)
        self.assertFalse(workers.usage()["usable"])
        log = self.root / "codex-invocations.jsonl"
        with mock.patch.dict(os.environ, {"FAKE_CODEX_WORKER_LOG": str(log)}):
            usage = workers.usage(refresh=True)
        self.assertTrue(usage["usable"], usage)
        self.assertEqual(usage["worker"]["provider"], "codex")
        self.assertEqual(usage["worker"]["model"], "gpt-terra-6.1")
        self.assertIsNone(self.store.meta("quota_zai"))
        greeting = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(greeting), 1, greeting)
        argv = greeting[0]["argv"]
        self.assertEqual(argv[0], str(self.fake))
        self.assertIn("exec", argv)
        self.assertIn("--sandbox", argv)  # the tool-free usage greeting shape
        self.assertIn("--output-last-message", argv)
        self.assertIn("hello", greeting[0]["prompt"].lower())
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)


class WorkerFallbackSwitchTests(unittest.TestCase):
    """Item 4b-3 (the switch) and 4b-4 (the resume rule): `roles.worker.
    fallback` takes over NEW calls while the primary worker's account is
    drained — one trigger only, the drained state at `worker start`, never
    errors, timeouts or bad reports, never a resume — and the first new
    call after the cooldown ends is back on the primary. `worker start`
    says which identity ran and why; a drained conversation is never
    continued on the fallback: resume keeps the recorded identity and
    refuses with the fresh-call guidance."""

    #: The one configured fallback these tests use: the Codex worker on its
    #: own account (spec item 4's gpt-terra-6.1 at high).
    FALLBACK = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.repo, check=True)
        self.fake = self.root / "bin" / "codex"
        self.fake.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_codex_worker.py",
                    self.fake)
        self.fake.chmod(0o700)
        pi = self.root / "bin" / "pi"
        pi.write_text("#!/bin/sh\n")
        pi.chmod(0o700)
        self.store = Store(self.root / "runtime")
        self.store.set_meta("codex_worker_probe",
                            {"ok": True, "version": "0.166.0", "checked_at": 0.0})
        self.reset = time.time() + 900

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def workers(self, **roles):
        cfg = Config(codex_bin=str(self.fake), pi_bin=str(self.root / "bin" / "pi"),
                     claude_bin="/usr/bin/true", scratch_dir=str(self.root / "scratch"),
                     roles=roles or None)
        instance = WorkerCalls(cfg, self.store, self.root / "home")
        self.runner = RecordingScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        return instance

    def drained(self, provider, reset=None):
        reset = self.reset if reset is None else reset
        self.store.set_meta(f"quota_{provider}", {"reset_at": reset,
                                                   "blocked_until": reset,
                                                   "source": "provider_error"})

    def finish(self, workers, call_id):
        """Give a fake-launched call the finished status a runner would
        write (a pi session file; a codex session id the resume gate reads)."""
        call_dir, spec, _ = workers.read(call_id)
        folder = Folder(spec["folder"])
        after = folder.snapshot(f"{REF_PREFIX}/{call_id}/after",
                                f"trypulacion {call_id} after",
                                workers.scratch(call_id), since=spec["base"])
        session = None
        if spec.get("worker_runtime", "pi") == "pi":
            session_dir = workers.session_dir(call_id)
            session_dir.mkdir(parents=True, exist_ok=True)
            session = session_dir / "conversation.jsonl"
            session.write_text("{}\n")
        workers.write_status(call_dir, state="finished", after=after, complete=True,
                             session=str(session) if session else None,
                             session_id="th_fake_0123456789abcdef",
                             report=json.dumps({"report_version": "2", "role": "implement",
                                                "status": "done", "complete": True,
                                                "summary": "done", "risks": "", "questions": [],
                                                "checks": []}))
        return after

    def assert_no_detached_runner(self):
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)

    def test_a_drained_primary_starts_new_calls_on_the_fallback_identity(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        self.drained("zai")
        started = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(started["status"], "started", started)
        # Which identity ran, and why — in the start output and the spec.
        self.assertEqual(started["runtime"], "codex")
        self.assertEqual(started["fallback"]["model"], "gpt-terra-6.1")
        self.assertEqual(started["fallback"]["switched_from"]["runtime"], "pi")
        self.assertIn("drained", started["fallback"]["reason"])
        _, spec, _ = workers.read(started["call_id"])
        self.assertEqual(spec["worker_runtime"], "codex")
        self.assertEqual((spec["model"], spec["effort"]), ("gpt-terra-6.1", "high"))
        self.assertEqual(spec["roles"]["worker"]["model"], "gpt-terra-6.1")
        self.assertEqual(spec["fallback"]["switched_from"]["runtime"], "pi")
        self.assert_no_detached_runner()

    def test_the_switch_never_happens_while_the_primary_is_usable(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        started = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "pi")
        self.assertNotIn("fallback", started)
        _, spec, _ = workers.read(started["call_id"])
        self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                         ("pi", "glm-5.3", "max"))
        self.assertNotIn("fallback", spec)

    def test_without_a_fallback_the_drained_refusal_stands(self):
        workers = self.workers()
        self.drained("zai")
        refused = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(refused["status"], "worker_drained")
        self.assertEqual(refused["reset_at"], self.reset)

    def test_the_cooldown_over_the_primary_takes_new_calls_back(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        self.drained("zai")
        self.assertEqual(workers.start(self.repo, STAGE, tools=["read"])["runtime"],
                         "codex")
        # The cooldown ends: the next NEW call reads the live window and is
        # back on the primary, fallback configured or not.
        self.drained("zai", reset=time.time() - 1)
        again = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(again["status"], "started", again)
        self.assertEqual(again["runtime"], "pi")
        self.assertNotIn("fallback", again)

    def test_a_drained_fallback_refuses_with_its_own_reset(self):
        # The switch happens, then the gate re-checks the account the call
        # will actually run on: a drained fallback account refuses with that
        # account's window, never silently falling back further.
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        later = time.time() + 1800
        self.drained("zai")
        self.drained("codex", reset=later)
        refused = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(refused["status"], "worker_drained")
        self.assertEqual(refused["reset_at"], later)

    def test_resuming_a_drained_primary_call_refuses_with_the_fresh_call_guidance(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        started = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(started["status"], "started", started)
        self.drained("zai")
        self.finish(workers, started["call_id"])
        refused = workers.resume(started["call_id"], "continue")
        self.assertEqual(refused["status"], "worker_drained")
        self.assertEqual(refused["reset_at"], self.reset)
        self.assertIn("Start a fresh call", refused["next"])
        self.assertIn("last report", refused["next"])
        # Review 2d263844b623 finding 4: the guidance says exactly what a
        # fresh call would run — the fallback, because the primary account is
        # the drained one and the fallback's is usable.
        self.assertIn("the configured fallback runtime 'codex'", refused["next"])
        self.assert_no_detached_runner()

    def test_the_resume_guidance_names_the_primary_when_the_fallback_is_drained(self):
        # Review 2d263844b623 finding 4: a fresh call runs the fallback only
        # while the primary account is drained and the fallback's is not —
        # resuming a drained FALLBACK conversation points at the usable
        # primary instead, never blindly at the fallback.
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        self.drained("zai")
        first = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(first["runtime"], "codex")
        self.finish(workers, first["call_id"])
        # The primary's cooldown ends; the fallback's begins.
        self.store.set_meta("quota_zai", {"reset_at": 0, "blocked_until": None,
                                           "source": "provider_error"})
        self.drained("codex")
        refused = workers.resume(first["call_id"], "continue")
        self.assertEqual(refused["status"], "worker_drained")
        self.assertIn("it would start on the primary runtime 'pi'", refused["next"])
        self.assertNotIn("fallback runtime 'codex'", refused["next"])
        self.assert_no_detached_runner()

    def test_resume_guidance_when_both_accounts_are_drained(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        started = workers.start(self.repo, STAGE, tools=["read"])
        self.finish(workers, started["call_id"])
        self.drained("zai")
        self.drained("codex")
        refused = workers.resume(started["call_id"], "continue")
        self.assertEqual(refused["status"], "worker_drained")
        self.assertNotIn("would start on the configured fallback", refused["next"])
        self.assertIn("reset", refused["next"])

    def test_drained_fallback_resume_labels_primary_correctly(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        self.drained("zai")
        started = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(started["runtime"], "codex")
        self.finish(workers, started["call_id"])
        self.drained("codex")
        refused = workers.resume(started["call_id"], "continue")
        self.assertIn("primary runtime 'pi'", refused["next"])
        self.assertNotIn("primary runtime 'codex'", refused["next"])

    def test_a_resume_of_a_fallback_call_keeps_its_recorded_identity(self):
        workers = self.workers(worker={"fallback": dict(self.FALLBACK)})
        self.drained("zai")
        first = workers.start(self.repo, STAGE, tools=["read"])
        self.assertEqual(first["runtime"], "codex")
        self.finish(workers, first["call_id"])
        # The zai account is still drained; the resume neither switches back
        # nor refuses — it keeps the recorded codex identity, whose own
        # account is usable.
        resumed = workers.resume(first["call_id"], "continue")
        self.assertEqual(resumed["status"], "started", resumed)
        self.assertEqual(resumed["runtime"], "codex")
        _, spec, _ = workers.read(resumed["call_id"])
        self.assertEqual((spec["model"], spec["effort"]), ("gpt-terra-6.1", "high"))
        self.assertEqual(spec["resume"]["from"], first["call_id"])
        self.assert_no_detached_runner()


class ReviewerFallbackTests(unittest.TestCase):
    """Item 4b-5: the Pi reviewer and OCR run on Z.ai too. When the
    reviewer's account is drained and a worker fallback is configured, a
    Pi-backend review runs on the fallback worker runtime with the
    read-only reviewer boundary, and the review record names the runtime;
    an OCR review stays OCR (held as drained, unchanged), and a fallback on
    the same drained account never switches the reviewer."""

    FALLBACK = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        from test_integrations import integration_fixture
        self.cfg, self.repo, self.memory, _ = integration_fixture(self.root)
        for argv in (["git", "init", "-q"], ["git", "config", "user.name", "t"],
                     ["git", "config", "user.email", "t@t"]):
            subprocess.run(argv, cwd=self.repo, check=True)
        (self.repo / "seed.txt").write_text("seed\n")
        subprocess.run(["git", "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "i"], cwd=self.repo, check=True)
        self.fake = self.root / "bin" / "codex"
        self.fake.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parent / "fixtures" / "fake_codex_worker.py",
                    self.fake)
        self.fake.chmod(0o700)
        self.cfg.codex_bin = str(self.fake)
        self.cfg.pi_bin = "/usr/bin/true"
        self.cfg.claude_bin = "/usr/bin/true"
        self.cfg.scratch_dir = str(self.root / "scratch")
        self.cfg.roles = {"worker": {"fallback": dict(self.FALLBACK)}}
        self.store = Store(self.root / "runtime")
        self.store.set_meta("codex_worker_probe",
                            {"ok": True, "version": "0.166.0", "checked_at": 0.0})
        self.workers = WorkerCalls(self.cfg, self.store, self.root / "home")
        self.runner = RecordingScriptedPi()
        patcher = mock.patch.object(worker_module.subprocess, "Popen",
                                    side_effect=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.spec_file = self.root / "approved-spec.md"
        self.spec_file.write_text("Approved fixture specification.\n")
        self.reset = time.time() + 900

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def drained(self, provider):
        self.store.set_meta(f"quota_{provider}", {"reset_at": self.reset,
                                                   "blocked_until": self.reset,
                                                   "source": "provider_error"})

    def implementer(self, workers=None):
        """One finished integrated implement call a review can build on."""
        workers = workers or self.workers
        started = workers.start(
            self.repo, {"title": "greeting", "task": "write greeting",
                        "acceptance": "exists", "role": "implement", "skills": []},
            tools=["read", "write"], mode="superpowers")
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = workers.read(started["call_id"])
        folder = Folder(spec["folder"])
        after = folder.snapshot(f"{REF_PREFIX}/{started['call_id']}/after",
                                f"trypulacion {started['call_id']} after",
                                workers.scratch(started["call_id"]), since=spec["base"])
        session_dir = workers.session_dir(started["call_id"])
        session_dir.mkdir(parents=True, exist_ok=True)
        session = session_dir / "conversation.jsonl"
        session.write_text("{}\n")
        workers.write_status(call_dir, state="finished", after=after, complete=True,
                             session=str(session),
                             report=json.dumps({"report_version": "2", "role": "implement",
                                                "status": "done", "complete": True,
                                                "summary": "done", "risks": "", "questions": [],
                                                "checks": []}))
        return started["call_id"]

    def test_an_integrated_implement_call_switches_to_the_fallback_too(self):
        # The switch under superpowers integration: no memory store is
        # granted (the codex runtime has no memory extension), the manifest
        # records the codex runtime, and the call runs the fallback identity.
        self.drained("zai")
        started = self.workers.start(
            self.repo, {"title": "greeting", "task": "write greeting",
                        "acceptance": "exists", "role": "implement",
                        "skills": ["ecc:python-patterns"]},
            tools=["read", "write"], mode="superpowers")
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "codex")
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(spec["integrations"]["worker_runtime"], "codex")
        self.assertIsNone(spec["integrations"]["memory_dir"])
        self.assertEqual((spec["model"], spec["effort"]), ("gpt-terra-6.1", "high"))
        self.assertEqual(spec["fallback"]["switched_from"]["runtime"], "pi")
        self.assertEqual(spec["codex"]["cwd"], str(self.repo))
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)

    def test_an_explicit_primary_effort_survives_the_switch(self):
        # Review 2d263844b623 finding 3: doctor --sandbox --live passes the
        # primary's effort explicitly; after the switch the launched identity
        # is the fallback's, so the caller's value must not fail the
        # integrated effort check — the call records the identity actually
        # launched (its own configured effort).
        self.drained("zai")
        started = self.workers.start(
            self.repo, {"title": "greeting", "task": "write greeting",
                        "acceptance": "exists", "role": "implement",
                        "skills": ["ecc:python-patterns"]},
            tools=["read", "write"], mode="superpowers", effort="max")
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "codex")
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual((spec["worker_runtime"], spec["effort"]), ("codex", "high"))

    def test_a_drained_pi_reviewer_runs_on_the_fallback_worker_runtime(self):
        self.cfg.roles["reviewer"] = {"fallback": dict(self.FALLBACK)}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        implementer = self.implementer()
        self.drained("zai")
        review = self.workers.review(implementer, self.spec_file)
        self.assertEqual(review["status"], "started", review)
        # The Pi-backend review ran on the fallback worker runtime, and the
        # record names it: runtime, identity and the switch reason.
        self.assertEqual(review["runtime"], "codex")
        self.assertEqual(review["fallback"]["switched_from"]["runtime"], "pi")
        self.assertIn("reviewer", review["fallback"]["reason"])
        _, spec, _ = self.workers.read(review["call_id"])
        self.assertEqual(spec["review_backend"], "pi")
        self.assertEqual(spec["worker_runtime"], "codex")
        self.assertEqual((spec["model"], spec["effort"]), ("gpt-terra-6.1", "high"))
        # The read-only reviewer boundary: the native permission table has
        # no workspace write — the scratch alone is writable, the folder is
        # read-only (no memory store exists on this runtime).
        table = spec["codex"]["filesystem"]
        self.assertNotIn(":workspace_roots", table)
        self.assertIn(f'"{self.workers.scratch(review["call_id"])}"="write"', table)
        for cmd in self.runner.real_launches:
            self.assertNotEqual(cmd[0], sys.executable, cmd)

    def test_fallback_review_requires_reviewer_probe_and_executes_report(self):
        self.cfg.roles["reviewer"] = {"fallback": dict(self.FALLBACK)}
        implementer = self.implementer()
        self.drained("zai")
        refused = self.workers.review(implementer, self.spec_file)
        self.assertEqual(refused["status"], "needs_setup")
        self.assertIn("doctor --sandbox --runtime codex", refused["next"])
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        started = self.workers.review(implementer, self.spec_file)
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual(spec["tools"], ["read", "grep", "find", "ls"])
        answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["role"], "task_review")
        self.assertIn("Only your scratch is writable", (call_dir / "prompt.txt").read_text())
        command = self.workers.command(spec, call_dir, None)
        disabled = ("multi_agent", "multi_agent_v2", "apps", "plugins", "hooks", "browser_use",
                    "computer_use", "in_app_browser", "image_generation", "code_mode", "artifact",
                    "goals", "view_image", "memories")
        self.assertEqual(command, [str(self.fake), "exec", "--ignore-user-config", "--ignore-rules",
                                   "--model", "gpt-terra-6.1", "-c", 'model_reasoning_effort="high"',
                                   "-c", 'approval_policy="never"', "--cd", str(self.repo),
                                   "-c", 'default_permissions="agent_manager"', "-c",
                                   "permissions.agent_manager.filesystem=" + spec["codex"]["filesystem"],
                                   "-c", "permissions.agent_manager.network.enabled=true", "--json",
                                   "--color", "never", *[flag for feature in disabled
                                                           for flag in ("--disable", feature)],
                                   "-c", 'web_search="disabled"', "-"])
        self.assertNotIn(":workspace_roots", spec["codex"]["filesystem"])
        self.assertIn(f'"{self.workers.scratch(started["call_id"])}"="write"', spec["codex"]["filesystem"])
        import tomllib
        table = tomllib.loads("filesystem = " + spec["codex"]["filesystem"])["filesystem"]
        self.assertEqual([path for path, access in table.items() if access == "write"],
                         [str(self.workers.scratch(started["call_id"]))])
        seen = json.loads((self.workers.scratch(started["call_id"]) / "seen.json").read_text())
        self.assertEqual(Path(seen["env"]["TMPDIR"]), self.workers.scratch(started["call_id"]))

    def test_reviewer_fallback_runs_real_review_with_its_own_identity(self):
        implementer = self.implementer()
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        self.drained("zai")
        started = self.workers.review(implementer, self.spec_file)
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                         ("codex", "gpt-terra-6.1", "high"))
        self.assertIn("started on the configured fallback", started["fallback"]["reason"])
        self.assertNotIn(":workspace_roots", spec["codex"]["filesystem"])
        answer = self.workers.execute(spec, call_dir, threading.Event())
        self.assertEqual(json.loads(answer)["role"], "task_review")

    def test_final_review_uses_reviewer_fallback(self):
        implementer = self.implementer()
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        self.drained("zai")
        started = self.workers.review(implementer, self.spec_file, final=True, base_call=implementer)
        self.assertEqual(started["status"], "started", started)
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual((spec["worker_runtime"], spec["stage"]["role"]), ("codex", "final_review"))

    def test_fixed_identity_override_replaces_each_role_identity(self):
        from agent_harness.runtimes import get
        identity = {"runtime": "codex", "model": "gpt-terra-6.1", "effort": "high"}
        self.cfg.roles = {"worker": dict(identity), "reviewer": dict(identity)}
        jcode = get("jcode")
        with mock.patch.object(jcode, "preflight", return_value={"model": "glm-5.3-flash", "effort": "max"}), \
                mock.patch.object(jcode, "pin_spec"):
            for role in ("implement", "task_review"):
                with self.subTest(role=role):
                    stage = {"title": "test", "task": "check", "acceptance": "checked", "role": role, "skills": []}
                    started = self.workers.start(self.repo, stage, tools=["read"], mode="superpowers", runtime="jcode")
                    self.assertEqual(started["status"], "started", started)
                    _, spec, _ = self.workers.read(started["call_id"])
                    role_key = "worker" if role == "implement" else "reviewer"
                    self.assertEqual((spec["worker_runtime"], spec["model"], spec["effort"]),
                                     ("jcode", "glm-5.3-flash", "max"))
                    self.assertEqual((spec["roles"][role_key]["model"], spec["roles"][role_key]["effort"]),
                                     ("glm-5.3-flash", "max"))

    def test_drained_reviewer_without_fallback_is_held(self):
        implementer = self.implementer()
        self.drained("zai")
        self.assertEqual(self.workers.review(implementer, self.spec_file)["status"], "worker_drained")

    def test_drained_reviewer_and_fallback_are_held(self):
        implementer = self.implementer()
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.drained("zai")
        self.drained("codex")
        self.assertEqual(self.workers.review(implementer, self.spec_file)["status"], "worker_drained")

    def test_review_retry_changes_runtime_and_keeps_candidate(self):
        from types import SimpleNamespace
        from agent_harness.workflow import SuperpowersWorkflow

        implementer = self.implementer()
        _, spec, status = self.workers.read(implementer)
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        pauses = []
        engine = SimpleNamespace(cfg=self.cfg, store=self.store, workers=self.workers,
                                 grants=lambda job: [], collect=lambda job, status: True,
                                 pause=lambda *args: pauses.append(args))
        workflow = SuperpowersWorkflow(engine)
        job = {"id": "retry-switch", "folder": str(self.repo), "stage_base": spec["base"],
               "job_base": spec["base"], "approved_spec": {"text": "approved"},
               "implementer_call": implementer, "stages": [{"title": "change", "skills": []}],
               "stage_index": 0, "phase": "task_review"}
        with mock.patch.object(workflow, "snapshot", return_value=status["after"]) as snapshot, \
                mock.patch.object(workflow, "save"):
            self.assertTrue(workflow.dispatch_review(job))
            original_head = job["review_candidate"]
            _, first, _ = self.workers.read(job["worker_call"])
            self.assertEqual(first["worker_runtime"], "pi")
            self.drained("zai")
            workflow.collect_review(job, {"state": "failed", "failure": {"kind": "exhausted"}})
            self.assertTrue(workflow.dispatch_review(job), pauses)
            _, second, _ = self.workers.read(job["worker_call"])
            self.assertEqual((second["worker_runtime"], second["integrations"]["worker_runtime"]),
                             ("codex", "codex"))
            self.assertEqual(job["review_candidate"], original_head)
            self.store.set_meta("quota_zai", {})
            self.drained("codex")
            workflow.collect_review(job, {"state": "failed", "failure": {"kind": "exhausted"}})
            self.assertTrue(workflow.dispatch_review(job), pauses)
            _, third, _ = self.workers.read(job["worker_call"])
            self.assertEqual((third["worker_runtime"], third["integrations"]["worker_runtime"]),
                             ("pi", "pi"))
            self.assertEqual(job["review_candidate"], original_head)
            self.assertEqual(snapshot.call_count, 1)

    def test_workflow_retries_ocr_after_fallback_and_cooldown_clears(self):
        from types import SimpleNamespace
        from agent_harness.workflow import SuperpowersWorkflow

        self.cfg.review_backend = "ocr"
        implementer = self.implementer()
        _, spec, status = self.workers.read(implementer)
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        self.drained("zai")
        engine = SimpleNamespace(cfg=self.cfg, store=self.store, workers=self.workers,
                                 grants=lambda job: [])
        workflow = SuperpowersWorkflow(engine)
        job = {"id": "retry", "folder": str(self.repo), "stage_base": spec["base"],
               "job_base": spec["base"], "approved_spec": {"text": "approved"},
               "implementer_call": implementer, "stages": [{"title": "change", "skills": []}],
               "stage_index": 0}
        with mock.patch.object(workflow, "snapshot", return_value=status["after"]), \
                mock.patch.object(workflow, "save"), \
                mock.patch.object(self.workers, "ocr_review", return_value={
                    "status": "held", "review_id": "ocr-retry",
                    "result": {"backend": "ocr", "complete": False}}):
            self.assertTrue(workflow.dispatch_review(job))
            _, review_spec, _ = self.workers.read(job["worker_call"])
            self.assertEqual(review_spec["worker_runtime"], "codex")
            self.assertEqual(job["review_backend"], "ocr")
            job["review_retry_integrations"] = review_spec["integrations"]
            job["review_retry_graph"] = review_spec.get("graph")
            self.store.set_meta("quota_zai", {})
            self.assertTrue(workflow.dispatch_review(job))
        self.assertEqual(job["independent_review"]["backend"], "ocr")
        self.assertIn("ocr-retry", job["review_calls"])

    def test_drained_ocr_reviewer_uses_fallback(self):
        self.cfg.review_backend = "ocr"
        implementer = self.implementer()
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        self.drained("zai")
        started = self.workers.review(implementer, self.spec_file)
        self.assertEqual(started["status"], "started", started)
        self.assertEqual(started["runtime"], "codex")

    def test_override_uses_matching_fallback_or_refuses(self):
        stage = {"title": "review", "task": "review", "acceptance": "reviewed",
                 "role": "task_review", "skills": []}
        self.cfg.roles = {"reviewer": {"fallback": dict(self.FALLBACK)}}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        started = self.workers.start(self.repo, stage, tools=["read"],
                                     mode="superpowers", runtime="codex")
        _, spec, _ = self.workers.read(started["call_id"])
        self.assertEqual((spec["model"], spec["effort"]), ("gpt-terra-6.1", "high"))
        self.cfg.roles = {}
        with self.assertRaisesRegex(ValueError, "reviewer.*pi.*codex.*fallback"):
            self.workers.start(self.repo, stage, tools=["read"],
                               mode="superpowers", runtime="codex")

    def test_direct_codex_reviewer_requires_probe(self):
        self.cfg.roles = {"reviewer": dict(self.FALLBACK)}
        stage = {"title": "review", "task": "review", "acceptance": "reviewed",
                 "role": "task_review", "skills": []}
        refused = self.workers.start(self.repo, stage, tools=["read"],
                                     mode="superpowers", runtime="codex")
        self.assertEqual(refused["status"], "needs_setup")
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        started = self.workers.start(self.repo, stage, tools=["read"],
                                     mode="superpowers", runtime="codex")
        self.assertEqual(started["status"], "started", started)

    def test_review_runtime_override_accepts_codex(self):
        implementer = self.implementer()
        self.cfg.roles = {"reviewer": dict(self.FALLBACK)}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        started = self.workers.review(implementer, self.spec_file, runtime="codex")
        self.assertEqual((started["status"], started["runtime"]), ("started", "codex"))

    def test_codex_reviewer_reports_drained_error(self):
        from agent_harness.runtimes.base import ProviderError
        self.cfg.roles = {"reviewer": dict(self.FALLBACK)}
        self.store.set_meta("codex_reviewer_probe", {"ok": True, "version": "0.166.0"})
        stage = {"title": "review", "task": "review", "acceptance": "reviewed",
                 "role": "task_review", "skills": []}
        started = self.workers.start(self.repo, stage, tools=["read"],
                                     mode="superpowers", runtime="codex")
        self.assertEqual(started["status"], "started", started)
        call_dir, spec, _ = self.workers.read(started["call_id"])
        Path(str(self.fake) + ".mode").write_text("drained")
        with self.assertRaises(ProviderError) as failure:
            self.workers.execute(spec, call_dir, threading.Event())
        self.assertTrue(failure.exception.exhausted)

    def test_an_ocr_review_stays_ocr_when_the_account_is_drained(self):
        self.cfg.review_backend = "ocr"
        implementer = self.implementer()
        self.drained("zai")
        record = {"status": "reviewed",
                  "result": {"backend": "ocr", "complete": True,
                             "quality_verdict": "pass", "findings": []},
                  "artifacts": {}}
        with mock.patch("agent_harness.plugins.ocr.reviewers.run_review",
                        return_value=record) as run:
            review = self.workers.review(implementer, self.spec_file)
        run.assert_called_once()
        self.assertEqual(review["backend"], "ocr")
        self.assertEqual(review["status"], "reviewed")
        # No reviewer worker call was created or switched anywhere: the only
        # call records are the implementer's and the OCR review record.
        kinds = sorted(path.parent.name for path in self.workers.calls.glob("*/call.json"))
        self.assertEqual(len(kinds), 2, kinds)

    def test_a_fallback_on_the_drained_account_never_switches_the_reviewer(self):
        # A codex primary worker with a pi fallback: the reviewer (pi, on the
        # zai account) may not switch to the fallback — it is the same
        # drained account — so the drained refusal stands.
        self.cfg.roles = {"worker": {"runtime": "codex", "model": "gpt-terra-6.1",
                                     "effort": "high",
                                     "fallback": {"runtime": "pi", "model": "glm-5.3",
                                                  "effort": "max"}},
                          "reviewer": {"runtime": "pi", "model": "glm-5.3", "effort": "max"}}
        self.drained("zai")
        refused = self.workers.start(
            self.repo, {"title": "review", "task": "review the evidence",
                        "acceptance": "verdicts", "role": "task_review", "skills": []},
            ["read", "grep", "find", "ls"], mode="superpowers")
        self.assertEqual(refused["status"], "worker_drained")
        self.assertEqual(refused["reset_at"], self.reset)


class StreamPumpTests(unittest.TestCase):
    """The Pi stream pump, driven in-process (the OCR review's regression
    class: the outer-host suites that feed real tool events through the pump
    skip inside a worker sandbox, so a NameError in the moved code would only
    surface on a real run — a >64 KB stream then blocks the child on a full
    pipe and every tool-using Pi call fails with a bogus transient)."""

    def test_tool_events_flow_through_the_pump(self):
        lines = [
            # A progress snapshot: re-sent message state, dropped from the log.
            '{"type":"message_update","text":"thinking…"}\n',
            '{"type":"tool_execution_start","toolCallId":"t1","toolName":"bash",'
            '"args":{"command":"echo hi"}}\n',
            '{"type":"tool_execution_end","toolCallId":"t1","toolName":"bash",'
            '"result":{"content":[{"type":"text","text":"hi\\n"}]}}\n',
            '{"type":"agent_end","willRetry":false,"messages":[]}\n',
        ]
        with tempfile.TemporaryDirectory() as tmp:
            activity = Path(tmp) / "activity.json"
            # While the tool is still open: the running tool and its target.
            copy_with_activity(io.StringIO("".join(lines[:2])), io.StringIO(), activity)
            running = json.loads(activity.read_text())
            self.assertEqual([tool["id"] for tool in running["running"]], ["t1"])
            self.assertEqual(running["running"][0]["tool"], "bash")
            self.assertEqual(running["running"][0]["target"], "echo hi")
            self.assertIn("last_output_at", running)
            # The whole run: progress dropped, everything else kept verbatim.
            out = io.StringIO()
            copy_with_activity(io.StringIO("".join(lines)), out, activity)
            self.assertEqual(out.getvalue(), "".join(lines[1:]))
            settled = json.loads(activity.read_text())
            self.assertEqual(settled["running"], [])


class SourceScanTests(unittest.TestCase):
    def test_no_runtime_name_branch_remains_in_the_core_modules(self):
        package = Path(agent_harness_file()).parent
        allowed = {pattern for pattern, _ in JUSTIFIED_EXCEPTIONS}
        for module in SCANNED_MODULES:
            text = (package / module).read_text(encoding="utf-8")
            for pattern in COMPARISON_PATTERNS + tuple(allowed):
                with self.subTest(module=module, pattern=pattern):
                    self.assertNotIn(pattern, text,
                                     f"{module} still compares on a runtime name: {pattern!r}; "
                                     "ask the adapter instead (spec item 8a)")


def agent_harness_file():
    import agent_harness
    return agent_harness.__file__


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
