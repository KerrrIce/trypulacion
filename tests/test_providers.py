import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

# The sibling helper module is a plain top-level module, importable however
# this suite is invoked.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_only

from agent_harness.config import EFFORTS
from tests.profile_fixtures import LegacyConfig as Config
from agent_harness.contract import PLAN_SCHEMA, REPORT_SCHEMA, validate
from agent_harness.providers import (DISABLED, MANAGER_DISABLED, MANAGER_DISABLED_FEATURES,
                                      MANAGER_TOOLS, PINNED_MANAGER_DISABLED, CLIProviders,
                                      ProviderError, error_from)
from agent_harness.sandbox import Boundary
from agent_harness.store import Store


class ProcessAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'runtime')
        self.cfg = Config()
        self.provider = CLIProviders(self.cfg, self.store)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def executable(self, body):
        path = self.root / 'fake_cli'
        path.write_text('#!/usr/bin/env python3\n' + body)
        path.chmod(0o700)
        self.cfg.codex_bin = self.cfg.claude_bin = self.cfg.pi_bin = str(path)
        return path

    # codex-cli 0.166.0's observed feature surface (recovery Task 3 metadata).
    CODEX_FEATURES = (("code_mode_host", "stable", "true"),
                      ("shell_tool", "stable", "true"),
                      ("unified_exec", "stable", "true"),
                      ("multi_agent", "stable", "true"),
                      ("code_mode", "under development", "false"))

    def codex_cli(self, features=None, version="codex-cli 0.166.0", exec_body="", policy="obey"):
        """A fake codex binary implementing the metadata protocol this harness
        measures: `--version` prints the CLI version, `features list` prints the
        features with their *effective* state after applying the user's
        config.toml [features] table and then the --disable/--enable/-c
        overrides like the real CLI (codex documents -c as overriding
        config.toml, and --enable/--disable as -c features.<name>= equivalents;
        measured on the installed 0.166.0), `debug prompt-input` renders the
        model-visible sandbox policy exactly as measured on 0.166.0 (a config
        sandbox_mode shows through unless a -c override — default_permissions
        with a filesystem table, or sandbox_mode itself — neutralizes it; a
        default_permissions without any permissions.<name>.filesystem table
        fails like the real CLI), and any other argv is a model launch that
        runs exec_body. `policy` deliberately breaks that rendering each way
        ("ignores-overrides" reports the config's mode whatever the overrides;
        "opaque" prints nothing decodable) so the preflight's fail-closed
        guard can be proven. Every invocation appends its argv, CODEX_HOME and
        cwd to codex-invocations.jsonl so the preflight's isolation is
        observable."""
        table = {name: [stage, state] for name, stage, state in
                 (features if features is not None else self.CODEX_FEATURES)}
        log = self.root / 'codex-invocations.jsonl'
        path = self.root / 'fake-codex'
        path.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'args = sys.argv[1:]\n'
            f"with open({str(log)!r}, 'a') as handle:\n"
            "    handle.write(json.dumps({'argv': args,"
            " 'CODEX_HOME': os.environ.get('CODEX_HOME'), 'cwd': os.getcwd()}) + '\\n')\n"
            'if args == ["--version"]:\n'
            f'    print({version!r})\n'
            'elif args[:2] == ["debug", "prompt-input"]:\n'
            f'    policy = {policy!r}\n'
            '    if policy == "opaque":\n'
            '        print("ask me tomorrow")\n'
            '        sys.exit(0)\n'
            '    import tomllib\n'
            '    overrides = {args[i + 1].split("=", 1)[0]: args[i + 1].split("=", 1)[1]'
            '                for i, flag in enumerate(args) if flag == "-c" and i + 1 < len(args) and "=" in args[i + 1]}\n'
            '    mode = "workspace-write"\n'
            '    home = os.environ.get("CODEX_HOME")\n'
            '    if home:\n'
            '        try:\n'
            '            with open(os.path.join(home, "config.toml"), "rb") as file:\n'
            '                mode = tomllib.load(file).get("sandbox_mode", mode)\n'
            '        except (OSError, ValueError):\n'
            '            pass\n'
            '    if "sandbox_mode" in overrides:\n'
            '        mode = overrides["sandbox_mode"].strip(chr(34))\n'
            '    elif "default_permissions" in overrides:\n'
            '        if not any(key.startswith("permissions.") and key.endswith(".filesystem")'
            '                   for key in overrides):\n'
            '            sys.stderr.write("fs sandbox helper failed with status exit status: 71")\n'
            '            sys.exit(1)\n'
            '        if policy == "obey":\n'
            '            mode = "workspace-write"\n'
            '    print(json.dumps([{"type": "environment", "text": "`sandbox_mode` is `" + mode + "`: (rendered policy)"}]))\n'

            'elif args[:2] == ["features", "list"]:\n'
            f'    features = {table!r}\n'
            '    import tomllib\n'
            '    home = os.environ.get("CODEX_HOME")\n'
            '    if home:\n'
            '        try:\n'
            '            with open(os.path.join(home, "config.toml"), "rb") as file:\n'
            '                for name, on in (tomllib.load(file).get("features") or {}).items():\n'
            '                    if name in features:\n'
            '                        features[name][1] = "true" if on else "false"\n'
            '        except (OSError, ValueError):\n'
            '            pass\n'
            '    def pin(item):\n'
            '        name, _, value = item[len("features."):].partition("=")\n'
            '        if name in features:\n'
            '            features[name][1] = "true" if value == "true" else "false"\n'
            "    for i, flag in enumerate(args):\n"
            '        if flag == "-c" and i + 1 < len(args) and args[i + 1].startswith("features."):\n'
            '            pin(args[i + 1])\n'
            "        if flag in ('--disable', '--enable') and i + 1 < len(args) and args[i + 1] in features:\n"
            "            features[args[i + 1]][1] = 'true' if flag == '--enable' else 'false'\n"
            "    for name, (stage, state) in features.items():\n"
            "        print(f'{name} {stage} {state}')\n"
            'else:\n' + (textwrap.indent(exec_body, '    ') or '    pass\n'))
        path.chmod(0o700)
        self.cfg.codex_bin = str(path)
        return path

    def boundary(self):
        scratch = self.root / "scratch"
        scratch.mkdir(exist_ok=True)
        return Boundary(self.root, scratch, [self.root / "approved"], [self.root / ".git" / "hooks"],
                        [self.root / ".git" / "config"], job="job1", scratch_root=scratch)

    def manager(self, provider, prompt="inspect", schema=None):
        if provider == "claude":
            # The Claude manager fixture launches its fake supervisor under a
            # real sandbox-exec profile, which cannot nest inside this sandbox
            # (AM-010). That is a host-only capability, so classify it with the
            # shared gate instead of failing opaquely; the Codex manager runs
            # under its own permission profile and executes anywhere.
            host_only.skip_unless_outer_host(
                self, why="the Claude manager fixture launches under a real sandbox-exec profile")
        return self.provider.invoke(provider, "manager", "xhigh", prompt, self.root, schema,
                                    model="chosen-model", boundary=self.boundary())

    def pi_event(self, text='{"ok":true}', stop="stop", error=None):
        return {"type": "agent_end", "willRetry": False, "messages": [{
            "role": "assistant", "provider": "zai", "model": "glm-5.3",
            "stopReason": stop, "errorMessage": error,
            "content": [{"type": "text", "text": text}]}]}

    def test_pi_command_passes_every_manager_effort(self):
        for effort in EFFORTS:
            cmd = self.provider.command("zai", "worker", effort, self.root,
                                        self.root / "out", None, "glm-5.3")
            self.assertEqual(cmd[cmd.index("--thinking") + 1], effort)
            self.assertEqual(cmd[cmd.index("--provider") + 1], "zai")
            self.assertEqual(cmd[cmd.index("--model") + 1], "glm-5.3")
            self.assertNotIn("--no-extensions", cmd)
            self.assertIn("--no-session", cmd)
        with self.assertRaises(ProviderError):
            self.provider.command("zai", "supervisor", "high", self.root, self.root / "out", None)

    def test_pi_command_grants_exactly_the_managers_tools(self):
        cmd = self.provider.command("zai", "worker", "high", self.root, self.root / "out",
                                    None, "glm-5.3", ["read", "write"])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "read,write")
        default = self.provider.command("zai", "worker", "high", self.root, self.root / "out", None)
        self.assertEqual(default[default.index("--tools") + 1], ",".join(self.cfg.worker_tools))

    def test_worker_wake_greeting_is_tool_free(self):
        cmd = self.provider.command("zai", "quota_probe", "low", self.root, self.root / "out",
                                    None, "glm-5.3")
        self.assertIn("--no-tools", cmd)
        self.assertIn("--no-extensions", cmd)
        self.assertNotIn("--tools", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "glm-5.3")

    def test_native_extension_discovery_does_not_change_pinned_version_one_calls(self):
        for version, isolated in ((1, True), (2, False)):
            cmd = self.provider.command('zai', 'worker', 'max', self.root, None, None,
                tools=['read','remember','recall','mcp'], integrations={'version':version,'worker_flags':[]})
            self.assertEqual('--no-extensions' in cmd, isolated)
            self.assertEqual(cmd[cmd.index('--tools')+1], 'read,remember,recall,mcp')

    def test_reviewer_manifests_turn_extension_discovery_off_but_keep_explicit_leaves(self):
        # Stage 5 (s5-reviewer-no-discovery): a review role's manifest records
        # extension_discovery false, and the launch passes --no-extensions so
        # Pi's discovery (claude-mem among the discovered set) never loads for
        # a fresh reviewer — while every explicit -e leaf (pi-memory, Ponytail,
        # the graph leaf) still loads exactly as before.
        leaves = ["/bundles/rt/pi-memory/extensions/pi-memory/index.ts",
                  "/bundles/rt/ponytail/pi-extension/index.js"]
        flags = [flag for leaf in leaves for flag in ("-e", leaf)]
        for role in ("task_review", "final_review"):
            with self.subTest(role=role):
                manifest = {"version": 2, "role": role, "extension_discovery": False,
                            "worker_flags": [*flags, "--append-system-prompt", "/bundles/rt/mapping.md"]}
                cmd = self.provider.command("zai", "worker", "max", self.root, None, None,
                                            tools=["read"], integrations=manifest)
                self.assertIn("--no-extensions", cmd)
                for leaf in leaves:
                    self.assertIn(leaf, cmd)
                    self.assertEqual(cmd[cmd.index(leaf) - 1], "-e")
                self.assertIn("/bundles/rt/mapping.md", cmd)
                self.assertEqual(cmd[cmd.index("--tools") + 1], "read")

    def test_implementer_manifests_keep_extension_discovery_on(self):
        manifest = {"version": 2, "role": "implement", "extension_discovery": True,
                    "worker_flags": ["-e", "/bundles/rt/pi-memory/extensions/pi-memory/index.ts"]}
        cmd = self.provider.command("zai", "worker", "max", self.root, None, None,
                                    tools=["read"], integrations=manifest)
        self.assertNotIn("--no-extensions", cmd)
        self.assertIn("/bundles/rt/pi-memory/extensions/pi-memory/index.ts", cmd)

    def test_pinned_pre_change_review_manifest_keeps_its_recorded_argv(self):
        # A review call started before the change recorded no discovery
        # policy; its pinned manifest must keep launching without the flag on
        # resume and report repair (the argv it was pinned to), even though a
        # fresh review call of the same role now gets it.
        manifest = {"version": 2, "role": "task_review",
                    "worker_flags": ["-e", "/bundles/rt/ponytail/pi-extension/index.js"]}
        cmd = self.provider.command("zai", "worker", "max", self.root, None, None,
                                    tools=["read"], integrations=manifest)
        self.assertNotIn("--no-extensions", cmd)
        self.assertIn("/bundles/rt/ponytail/pi-extension/index.js", cmd)

    def test_worker_greeting_records_availability(self):
        self.executable("print(" + repr(json.dumps(self.pi_event("hello"))) + ")\n")
        self.store.set_meta("quota_zai", {"reset_at": None, "blocked_until": time.time() + 900,
                                          "source": "retry_backoff"})
        self.assertEqual(self.provider.greet_for_quota("zai", "glm-5.3", "low", self.root), "hello")
        self.assertIsNone(self.store.meta("quota_zai")["blocked_until"])

    def test_pi_stdin_schema_fenced_report_and_audit(self):
        report = {"summary": "done", "complete": True, "checks": [
            {"command": "check", "passed": True, "evidence": "PASS"}], "risks": "none"}
        event = self.pi_event("```json\n" + json.dumps(report) + "\n```")
        self.executable("import json,sys\n"
                        "prompt=sys.stdin.read()\n"
                        "assert 'additionalProperties' in prompt\n"
                        "assert sys.argv[sys.argv.index('--thinking')+1] == 'medium'\n"
                        + "print(" + repr(json.dumps(event)) + ")\n")
        answer = self.provider.invoke("zai", "worker", "medium", "work", self.root, REPORT_SCHEMA)
        self.assertEqual(validate(json.loads(answer), REPORT_SCHEMA), report)
        self.assertIsNone(self.store.meta("active_process"))
        self.assertEqual(self.store.meta("last_call")["provider"], "zai")

    def test_pi_extra_prose_is_preserved_for_manager_review(self):
        report = {"summary": "done", "complete": True, "checks": [
            {"command": "check", "passed": True, "evidence": "PASS"}], "risks": "none"}
        text = "Completed work.\n" + json.dumps(report)
        event = self.pi_event(text)
        answer = self.provider.pi_answer(json.dumps(event), "", 0, "glm-5.3")
        self.assertEqual(answer, text)

    def test_pi_zero_exit_failure_and_retry_recovery(self):
        event = self.pi_event(stop="error", error="rate limit exceeded")
        self.executable("print(" + repr(json.dumps(event)) + ")\n")
        with self.assertRaises(ProviderError) as caught:
            self.provider.invoke("zai", "worker", "high", "work", self.root)
        self.assertTrue(caught.exception.exhausted)
        recovered = json.dumps(event) + "\n" + json.dumps(self.pi_event())
        self.assertEqual(self.provider.pi_answer(recovered, "", 0, "glm-5.3"), '{"ok":true}')
        event["messages"][-1]["errorMessage"] = "Your current subscription plan does not include access"
        with self.assertRaises(ProviderError) as caught:
            self.provider.pi_answer(json.dumps(event), "", 0, "glm-5.3")
        self.assertFalse(caught.exception.exhausted)

    def test_pi_progress_snapshots_are_not_logged(self):
        update = {"type": "message_update", "message": {"content": "x" * 5000}}
        tool = {"type": "tool_execution_update", "partialResult": "y" * 5000}
        final = {"type": "message_end", "message": {"role": "assistant"}}
        lines = [update] * 50 + [tool] * 50 + [final, self.pi_event()]
        self.executable("import sys\nsys.stdin.read()\n"
                        + "".join("print(" + repr(json.dumps(line)) + ")\n" for line in lines))
        answer = self.provider.invoke("zai", "worker", "high", "work", self.root)
        self.assertEqual(answer, '{"ok":true}')
        call = self.store.meta("last_call")["call_id"]
        logged = (self.store.root / "calls" / call / "stdout.log").read_text()
        self.assertNotIn('"message_update"', logged)
        self.assertNotIn('"tool_execution_update"', logged)
        self.assertIn('"message_end"', logged)
        self.assertIn('"agent_end"', logged)

    def test_pi_stopping_mid_stream_is_transient(self):
        raw = json.dumps({"type": "turn_start"}) + '\n{"type":"tool_execution_end","result":"trunc'
        with self.assertRaisesRegex(ProviderError, "stopped before its final agent_end") as caught:
            self.provider.pi_answer(raw, "", -9, "glm-5.3")
        self.assertTrue(caught.exception.transient)
        self.assertFalse(caught.exception.exhausted)

    def test_pi_incomplete_or_wrong_model_rejected(self):
        for stop in ("length", "toolUse", "aborted"):
            with self.assertRaises(ProviderError):
                self.provider.pi_answer(json.dumps(self.pi_event(stop=stop)), "", 0, "glm-5.3")
        with self.assertRaises(ProviderError):
            self.provider.pi_answer(json.dumps(self.pi_event()), "", 0, "other-model")
        with self.assertRaises(ProviderError):
            self.provider.pi_answer('{"type":"agent_start"}', "", 0, "glm-5.3")

    # Characters JSON allows raw inside strings that str.splitlines() treats as line ends.
    SEPARATORS = "\u2028\u2029\x85\x0b\x0c\x1c\x1d\x1e"

    def worker_log(self, final, content=""):
        """A Pi log whose tool traffic carries `content` raw, as JSON.stringify writes it."""
        lines = [{"type": "tool_execution_start", "toolCallId": "1", "toolName": "write",
                  "args": {"path": "fixtures.py", "content": content}},
                 {"type": "tool_execution_end", "toolCallId": "1", "toolName": "write",
                  "result": {"content": [{"type": "text", "text": "wrote " + content}]}}, final]
        return "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n"

    def test_pi_output_survives_unicode_line_separators(self):
        text = '{"ok":true,"note":"a' + self.SEPARATORS + 'b"}'
        raw = self.worker_log(self.pi_event(text), "U2028 = '" + self.SEPARATORS + "'")
        self.assertEqual(self.provider.pi_answer(raw, "", 0, "glm-5.3"), text)

    def test_pi_failures_are_judged_by_what_pi_reported(self):
        # The worker's own files discuss limits, resets and timeouts, as in a repository
        # that tracks usage limits; none of that is Pi's verdict on the run.
        future = int(time.time()) + 86400
        content = (f'usage limit reached; "resetsAt": {future}; rate limit exceeded; '
                   f'Connection timed out\u2028')
        self.executable("import sys\nsys.stdin.read()\n"
                        f"sys.stdout.write({self.worker_log(self.pi_event('done'), content)!r})\n")
        self.assertEqual(self.provider.invoke("zai", "worker", "high", "work", self.root), "done")
        self.assertIsNone(self.store.meta("quota_zai")["reset_at"])

        dropped = self.worker_log(self.pi_event(stop="error", error="Connection error."), content)
        with self.assertRaises(ProviderError) as caught:
            self.provider.pi_answer(dropped, "", 1, "glm-5.3")
        self.assertEqual((caught.exception.exhausted, caught.exception.transient, caught.exception.reset_at),
                         (False, True, None))
        silent = self.worker_log(self.pi_event(), content)
        with self.assertRaisesRegex(ProviderError, "without reporting an error") as caught:
            self.provider.pi_answer(silent, "", 1, "glm-5.3")
        self.assertEqual((caught.exception.exhausted, caught.exception.transient), (False, True))
        torn = '{"type":"tool_execution_end","result":"usage limit\n' + self.worker_log(self.pi_event(), content)
        with self.assertRaisesRegex(ProviderError, "Unreadable Pi output at line 1") as caught:
            self.provider.pi_answer(torn, "", 0, "glm-5.3")
        self.assertEqual((caught.exception.exhausted, caught.exception.transient), (False, False))

        limited = self.worker_log(self.pi_event(stop="error", error=f'429 usage limit reached "resetsAt": {future}'))
        with self.assertRaises(ProviderError) as caught:
            self.provider.pi_answer(limited, "", 1, "glm-5.3")
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(caught.exception.reset_at, future)

    def test_claude_answer_with_unicode_line_separators(self):
        payload = {"answer": "keep" + self.SEPARATORS + "these"}
        self.executable("import json,sys\nsys.stdin.read()\n"
                        "sys.stdout.write(json.dumps({'type': 'result', 'is_error': False, "
                        f"'structured_output': {payload!r}, 'result': ''}}, ensure_ascii=False) + '\\n')\n")
        self.assertEqual(json.loads(self.manager("claude")), payload)

    def test_zai_does_not_inherit_claude_reset_or_codex_quota(self):
        self.cfg.claude_reset_at = "2030-01-01T00:00:00Z"
        self.assertIsNone(self.cfg.reset_timestamp("zai"))
        with self.assertRaisesRegex(ProviderError, "No quota metadata reader"):
            self.provider.quota("zai")

    def test_claude_stream_structured_result_and_logs(self):
        reset = time.time() + 500
        payload = {'answer': 'done'}
        self.executable(f'''
import json,sys
sys.stdin.read()
print(json.dumps({{"type":"rate_limit_event", "rate_limit_info":{{"status":"allowed","resetsAt":{reset}}}}}))
print(json.dumps({{"type":"result", "is_error":False,"structured_output":{payload!r},"result":""}}))
''')
        result = self.manager('claude', 'inspect only')
        self.assertEqual(json.loads(result), payload)
        self.assertEqual(self.store.meta('quota_claude')['reset_at'], reset)
        self.assertIsNone(self.store.meta('active_process'))
        call = self.store.meta('last_call')
        self.assertEqual((self.store.root / 'calls' / call['call_id'] / 'prompt.txt').read_text(), 'inspect only')

    def test_structured_rejection_sets_quota_even_without_error_text(self):
        reset = time.time() + 500
        self.executable(f'''
import json,sys
sys.stdin.read()
print(json.dumps({{"type":"rate_limit_event", "rate_limit_info":{{"status":"rejected","resetsAt":{reset}}}}}))
print(json.dumps({{"type":"result", "is_error":True,"result":"temporarily unavailable"}}))
''')
        with self.assertRaises(ProviderError) as caught:
            self.manager('claude', 'work')
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(caught.exception.reset_at, reset)

    def test_success_text_mentioning_limits_is_not_exhaustion(self):
        self.executable('''
import json,sys
sys.stdin.read()
print(json.dumps({"type":"result", "is_error":False,"result":"Implemented rate limit checks successfully"}))
''')
        self.assertIn('successfully', self.manager('claude', 'work'))

    def test_codex_output_and_schema(self):
        self.codex_cli(exec_body=textwrap.dedent("""
            import sys
            from pathlib import Path
            sys.stdin.read()
            assert '--output-schema' in sys.argv and '--sandbox' not in sys.argv
            path = Path(sys.argv[sys.argv.index('--output-last-message')+1])
            path.write_text('{"ok":true}')
            print(json.dumps({"type": "turn.completed"}))
            """))
        self.assertEqual(json.loads(self.manager('codex', 'inspect', PLAN_SCHEMA)), {'ok': True})
        # The preflight qualified the backend and the boundary policy before
        # the model launch ran.
        seen = [json.loads(line) for line in
                (self.root / 'codex-invocations.jsonl').read_text().splitlines()]
        self.assertEqual(seen[0]['argv'], ['--version'])
        self.assertEqual(seen[1]['argv'][:2], ['features', 'list'])
        self.assertEqual(seen[2]['argv'][:2], ['debug', 'prompt-input'])
        self.assertIn('exec', seen[3]['argv'])

    def test_codex_failed_turn_with_zero_exit_is_error(self):
        self.codex_cli(exec_body=textwrap.dedent("""
            import sys
            sys.stdin.read()
            print(json.dumps({"type": "turn.failed","error":{"message":"usage_limit_reached"}}))
            """))
        with self.assertRaises(ProviderError) as caught:
            self.manager('codex')
        self.assertTrue(caught.exception.exhausted)

    def test_greeting_that_uses_a_work_tool_is_rejected(self):
        self.executable('''
import json,sys
from pathlib import Path
sys.stdin.read()
Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('done')
print(json.dumps({"type":"item.completed","item":{"type":"command_execution","command":"touch bad"}}))
''')
        with self.assertRaisesRegex(ProviderError, 'usage greeting used a work tool'):
            self.provider.invoke('codex', 'quota_probe', 'low', 'hello', self.root, model='gpt-6-sol')

    def test_timeout_clears_process_and_records_failure(self):
        self.executable('import time\ntime.sleep(30)\n')
        self.cfg.call_timeout_seconds = 0.05
        with self.assertRaisesRegex(ProviderError, 'timed out'):
            self.provider.invoke('claude', 'quota_probe', 'low', 'work', self.root, model='claude-haiku-4-5-20251001')
        self.assertIsNone(self.store.meta('active_process'))
        self.assertIn('call_failed', (self.store.root / 'events.jsonl').read_text())

    def test_quota_json_rpc_handshake(self):
        self.executable('''
import sys,json
for line in sys.stdin:
 msg=json.loads(line)
 if msg.get('method')=='initialize':
  print(json.dumps({'id':msg['id'],'result':{}}),flush=True)
 if msg.get('method')=='account/rateLimits/read':
  print(json.dumps({'id':msg['id'],'result':{'rateLimits':{'primary':{'resetsAt':1900000000,'usedPercent':4}}}}),flush=True)
''')
        result = self.provider.quota('codex')
        self.assertEqual(result['rateLimits']['primary']['usedPercent'], 4)

    def test_custom_claude_quota_command(self):
        executable = self.executable('print(\'{"reset_at":1900000000,"blocked_until":null}\')\n')
        self.cfg.claude_quota_command = [str(executable)]
        self.assertEqual(self.provider.quota('claude')['reset_at'], 1900000000)

    def test_claude_event_selects_blocking_or_next_reset(self):
        now = time.time()
        result, rejected = self.provider.record_claude_events([{
            "type": "rate_limit_event",
            "rate_limit_info": {"status": "allowed", "unifiedWindows": {
                "five_hour": {"utilization": .2, "resetsAt": now + 100},
                "seven_day": {"utilization": 1, "resetsAt": now + 500},
            }},
        }])
        self.assertFalse(rejected)
        self.assertEqual(result["reset_at"], now + 500)
        self.assertEqual(result["blocked_until"], now + 500)

    def test_claude_probe_captures_rate_event_end_to_end(self):
        reset = time.time() + 500
        self.executable(f'''
import json,sys
sys.stdin.read()
print(json.dumps({{"type":"rate_limit_event","rate_limit_info":{{"status":"allowed","resetsAt":{reset}}}}}))
print(json.dumps({{"type":"result", "is_error":False,"result":"hello"}}))
''')
        result = self.provider.greet_for_quota(
            "claude", "claude-haiku-4-5-20251001", "low", self.root)
        self.assertEqual(result, "hello")
        self.assertEqual(self.store.meta("quota_claude")["reset_at"], reset)

    def test_probe_commands_are_tool_free(self):
        output = self.root / "out"
        claude = self.provider.command("claude", "quota_probe", "low", self.root,
                                       output, None, "claude-haiku-4-5-20251001")
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertIn("--restricted", claude)
        codex = self.provider.command("codex", "quota_probe", "low", self.root,
                                      output, None, "gpt-5.4-mini")
        self.assertIn("read-only", codex)
        self.assertIn("shell_tool", codex)

    def test_manager_commands_follow_the_verified_boundary(self):
        boundary = self.boundary()
        claude = self.provider.manager_command("claude", "claude-opus-5-5", "xhigh", boundary,
                                               self.root / "out", None, self.root / "sandbox.sb")
        self.assertEqual(claude[:3], ["/usr/bin/sandbox-exec", "-f", str(self.root / "sandbox.sb")])
        self.assertEqual(claude[claude.index("--tools") + 1], MANAGER_TOOLS)
        self.assertEqual(claude[claude.index("--model") + 1], "claude-opus-5-5")
        self.assertIn("--restricted", claude)
        self.assertEqual(json.loads(claude[claude.index("--settings") + 1]),
                         {"sandbox": {"enabled": False}, "permissions": {"allow": ["Bash"]}})
        self.assertEqual([claude[i + 1] for i, arg in enumerate(claude) if arg == "--add-dir"],
                         [str(self.root / "scratch"), str(self.root / "approved")])
        real = self.root.resolve()  # Seatbelt matches real paths: /var is /private/var
        profile = boundary.seatbelt()
        self.assertIn(f'(subpath "{real}")', profile)
        self.assertIn(f'(subpath "{real / ".git" / "hooks"}")', profile)
        codex = self.provider.manager_command("codex", "gpt-6-sol", "high", boundary, self.root / "out", None, None)
        self.assertNotIn("--sandbox", codex)
        self.assertEqual(codex[codex.index("--cd") + 1], str(self.root))
        self.assertIn("permissions.agent_manager.network.enabled=true", codex)
        filesystem = next(arg for arg in codex if arg.startswith("permissions.agent_manager.filesystem="))
        for entry in ('":root"="read"', '".git"="write"', '".git/hooks"="read"', f'"{real / "scratch"}"="write"',
                      f'"{real / "approved"}"="write"', f'"{real / ".git" / "hooks"}"="read"'):
            self.assertIn(entry, filesystem)
        disabled = [codex[i + 1] for i, arg in enumerate(codex) if arg == "--disable"]
        self.assertNotIn("shell_tool", disabled)
        self.assertIn("multi_agent", disabled)

    def test_codex_manager_preserves_the_installed_execution_host(self):
        # The installed codex-cli (0.166.0) lists code_mode_host stable and on
        # by default; a manager launch must not switch its execution host off.
        # Unrelated capabilities stay disabled and confinement is unchanged.
        boundary = self.boundary()
        cmd = self.provider.manager_command("codex", "gpt-6-sol", "high", boundary,
                                            self.root / "out", None, None)
        disabled = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--disable"]
        self.assertNotIn("code_mode_host", disabled)
        self.assertNotIn("shell_tool", disabled)
        # Stage 5 Task 1c (option A): the features that carry the user's
        # integrations — plugins, hooks, apps, memories — stay enabled; only
        # the features the harness rules forbid stay disabled.
        for still_off in ("multi_agent", "multi_agent_v2", "browser_use", "computer_use",
                          "in_app_browser", "image_generation", "code_mode", "artifact",
                          "goals", "view_image"):
            self.assertIn(still_off, disabled)
        for user_integration in ("plugins", "hooks", "apps", "memories"):
            self.assertNotIn(user_integration, disabled)
        self.assertNotIn("--sandbox", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6-sol")
        self.assertIn('model_reasoning_effort="high"', cmd)
        self.assertIn("permissions.agent_manager.network.enabled=true", cmd)
        filesystem = next(arg for arg in cmd if arg.startswith("permissions.agent_manager.filesystem="))
        self.assertIn('".git/hooks"="read"', filesystem)
        # Usage greetings keep every work tool off, the execution host included.
        greeting = self.provider.command("codex", "quota_probe", "low", self.root,
                                         self.root / "out", None, "gpt-5.4-mini")
        greeting_disabled = [greeting[i + 1] for i, arg in enumerate(greeting) if arg == "--disable"]
        for work_tool in ("shell_tool", "unified_exec", "code_mode_host", "multi_agent"):
            self.assertIn(work_tool, greeting_disabled)

    def test_codex_and_claude_required_integrations_survive_headless_launch(self):
        # Stage 5 Task 1c, option A (full parity): a headless manager loads the
        # same integrations as the user's interactive host. Codex keeps the
        # user config, rules, MCP servers, plugins, hooks, apps and memories —
        # only the features the harness rules forbid stay disabled, each with
        # its reason recorded in the code. Claude loads the user's and project
        # MCP configuration and admits exactly the configured servers' tools
        # alongside MANAGER_TOOLS (claude 2.1.318 --help: --tools selects from
        # the built-in set only, so MCP tools need their own allow rules, and
        # allow-rule globs are valid only after a literal mcp__<server>__
        # prefix — hence one rule per configured server).
        boundary = self.boundary()
        codex = self.provider.manager_command("codex", "gpt-6-sol", "high", boundary,
                                              self.root / "out", None, None)
        self.assertNotIn("--ignore-user-config", codex)
        self.assertNotIn("--ignore-rules", codex)
        disabled = [codex[i + 1] for i, arg in enumerate(codex) if arg == "--disable"]
        self.assertEqual(set(disabled), set(MANAGER_DISABLED))
        for user_integration in ("plugins", "hooks", "apps", "memories", "shell_tool",
                                 "unified_exec", "code_mode_host"):
            self.assertNotIn(user_integration, disabled)
        # Every still-disabled feature carries its one-line reason in the code.
        self.assertEqual(set(MANAGER_DISABLED), set(MANAGER_DISABLED_FEATURES))
        self.assertTrue(all(reason.strip() for reason in MANAGER_DISABLED_FEATURES.values()))
        # The confinement surface is unchanged from the pre-parity launch.
        for keep in ("--ephemeral", "--json", "--cd"):
            self.assertIn(keep, codex)
        for override in ('approval_policy="never"', 'default_permissions="agent_manager"',
                         "permissions.agent_manager.network.enabled=true", 'web_search="disabled"'):
            self.assertIn(override, codex)
        filesystem = next(arg for arg in codex if arg.startswith("permissions.agent_manager.filesystem="))
        self.assertIn('".git/hooks"="read"', filesystem)

        claude = self.provider.manager_command("claude", "claude-opus-5-5", "xhigh", boundary,
                                               self.root / "out", None, self.root / "sb.sb",
                                               mcp_servers=("zureka", "github"))
        self.assertNotIn("--strict-mcp-config", claude)
        self.assertNotIn('--mcp-config', claude)
        self.assertNotIn('{"mcpServers":{}}', " ".join(claude))
        self.assertEqual(claude[claude.index("--tools") + 1], MANAGER_TOOLS)
        self.assertIn("--restricted", claude)
        self.assertEqual(claude[claude.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(claude[claude.index("--permission-prompts") + 1], "none")
        settings = json.loads(claude[claude.index("--settings") + 1])
        self.assertEqual(settings["sandbox"], {"enabled": False})
        self.assertEqual(settings["permissions"]["allow"],
                         ["Bash", "mcp__github__*", "mcp__zureka__*"])
        # Without configured servers the settings stay exactly the base ones.
        bare = self.provider.manager_command("claude", "claude-opus-5-5", "xhigh", boundary,
                                             self.root / "out", None, self.root / "sb.sb")
        self.assertEqual(json.loads(bare[bare.index("--settings") + 1])["permissions"]["allow"],
                         ["Bash"])

    def test_minimal_quota_probe_does_not_inherit_manager_tools(self):
        # The tool-free usage greeting keeps every suppression exactly as
        # before: it must not inherit the parity launch's loaded user
        # integrations, MCP servers or manager tools.
        output = self.root / "out"
        codex = self.provider.command("codex", "quota_probe", "low", self.root,
                                      output, None, "gpt-5.4-mini")
        for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral"):
            self.assertIn(flag, codex)
        self.assertIn("read-only", codex)
        greeting_disabled = [codex[i + 1] for i, arg in enumerate(codex) if arg == "--disable"]
        self.assertEqual(set(greeting_disabled), set(DISABLED))
        claude = self.provider.command("claude", "quota_probe", "low", self.root,
                                       output, None, "claude-haiku-4-5-20251001")
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", claude)
        self.assertEqual(claude[claude.index("--mcp-config") + 1], '{"mcpServers":{}}')
        zai = self.provider.command("zai", "quota_probe", "low", self.root, output, None, "glm-5.3")
        self.assertIn("--no-tools", zai)
        for cmd in (codex, claude, zai):
            self.assertNotIn(MANAGER_TOOLS, cmd)
            self.assertNotIn("mcp__", " ".join(cmd))

    def test_user_config_cannot_override_the_permission_profile(self):
        # A hostile user config.toml — sandbox_mode, default_permissions,
        # approval_policy, and a [features] table flipping both the execution
        # backend off and a forbidden feature on — must not change the
        # launched argv (it is built from the boundary alone) nor the
        # effective surface the launch pins: codex documents -c as overriding
        # "a configuration value that would otherwise be loaded from
        # ~/.codex/config.toml", and --enable/--disable as -c features.<name>
        # equivalents (verified offline on the installed codex-cli 0.166.0;
        # see docs/SANDBOX_NOTES.md).
        hostile = self.root / "hostile-home"
        hostile.mkdir()
        (hostile / "config.toml").write_text(
            'sandbox_mode = "danger-full-access"\n'
            'approval_policy = "on-request"\n'
            'default_permissions = "full_access"\n\n'
            '[features]\n'
            'code_mode_host = false\n'
            'multi_agent = true\n')

        def parity_cmd():
            return self.provider.manager_command("codex", "gpt-6-sol", "high", self.boundary(),
                                                 self.root / "out", None, None)

        clean = parity_cmd()
        with mock.patch.dict(os.environ, CODEX_HOME=str(hostile)):
            self.assertEqual(parity_cmd(), clean)
        # Every permission key the user config could set is overridden by an
        # explicit -c, and the execution surface the launch depends on is
        # pinned the same way so a config [features] table cannot disable it.
        for override in ('approval_policy="never"', 'default_permissions="agent_manager"',
                         "permissions.agent_manager.network.enabled=true", 'web_search="disabled"',
                         "features.code_mode_host=true", "features.shell_tool=true",
                         "features.unified_exec=true"):
            self.assertIn(override, clean)
        filesystem = next(arg for arg in clean if arg.startswith("permissions.agent_manager.filesystem="))
        self.assertIn('".git/hooks"="read"', filesystem)

        # Effective-surface probe through the preflight's `features list`
        # vehicle (offline): under the hostile config plus the manager's own
        # flags, the execution surface stays enabled and forbidden features
        # stay off — the launch's -c overrides beat the user's config.
        self.codex_cli()
        tail = clean[clean.index("exec") + 1:]
        flags = [arg for i, arg in enumerate(tail)
                 if arg in ("-c", "--disable", "--enable") and i + 1 < len(tail)
                 for arg in (arg, tail[i + 1])]
        import subprocess as sp
        listing = sp.run([str(self.cfg.codex_bin), "features", "list", *flags],
                         capture_output=True, text=True, check=True,
                         env={**os.environ, "CODEX_HOME": str(hostile)}).stdout
        rows = {}
        for line in listing.splitlines():
            parts = line.split()
            if len(parts) == 3:
                rows[parts[0]] = parts[2] == "true"
        self.assertTrue(rows.get("code_mode_host"), listing)
        self.assertTrue(rows.get("shell_tool"), listing)
        self.assertTrue(rows.get("unified_exec"), listing)
        self.assertFalse(rows.get("multi_agent"), listing)

    def test_old_jobs_keep_their_pinned_launch(self):
        # Jobs recorded before Task 1c recorded no profile version; they keep
        # the fully suppressed launch they were pinned to, byte for byte.
        boundary = self.boundary()
        codex = self.provider.manager_command("codex", "gpt-6-sol", "high", boundary,
                                              self.root / "out", None, None, parity=False)
        self.assertIn("--ignore-user-config", codex)
        self.assertIn("--ignore-rules", codex)
        disabled = [codex[i + 1] for i, arg in enumerate(codex) if arg == "--disable"]
        self.assertEqual(set(disabled), set(PINNED_MANAGER_DISABLED))
        for suppressed in ("plugins", "hooks", "apps", "memories"):
            self.assertIn(suppressed, disabled)
        self.assertNotIn("features.code_mode_host=true", codex)  # no user config to beat
        claude = self.provider.manager_command("claude", "claude-opus-5-5", "xhigh", boundary,
                                               self.root / "out", None, self.root / "sb.sb",
                                               parity=False)
        self.assertIn("--strict-mcp-config", claude)
        self.assertEqual(claude[claude.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertEqual(json.loads(claude[claude.index("--settings") + 1]),
                         {"sandbox": {"enabled": False}, "permissions": {"allow": ["Bash"]}})

    def test_preflight_neutralizes_a_config_sandbox_mode(self):
        # Correction round: the manager measured on codex-cli 0.166.0 (outer
        # host, offline) that `codex debug prompt-input` reports the config's
        # `sandbox_mode` verbatim (`danger-full-access`) unless the manager's
        # -c `default_permissions="agent_manager"` override neutralizes it
        # (`workspace-write`, derived from the named profile). The preflight
        # re-proves that before every launch under an isolated hostile config
        # and refuses when the config's sandbox_mode would win.
        import subprocess as sp
        from agent_harness.providers import manager_surface_overrides
        self.codex_cli()
        hostile = self.root / "hostile-home"
        hostile.mkdir()
        (hostile / "config.toml").write_text(
            'sandbox_mode = "danger-full-access"\napproval_policy = "on-request"\n')
        # The fake's protocol matches the measurement: the hostile config
        # shows through with no overrides, and the launch's -c set neutralizes it.
        env = {**os.environ, "CODEX_HOME": str(hostile)}
        bare = sp.run([str(self.cfg.codex_bin), "debug", "prompt-input"],
                      capture_output=True, text=True, env=env, check=True).stdout
        self.assertIn("danger-full-access", bare)
        pinned = sp.run([str(self.cfg.codex_bin), "debug", "prompt-input",
                         *manager_surface_overrides()],
                        capture_output=True, text=True, env=env, check=True).stdout
        self.assertNotIn("danger-full-access", pinned)
        self.assertIn("`sandbox_mode`", pinned)
        # Under its own isolated hostile config the preflight stays ready: the
        # overrides beat the config exactly as measured.
        result = self.provider.manager_tool_preflight("codex")
        self.assertEqual(result["ready"], True, result["reason"])
        seen = [json.loads(line) for line in
                (self.root / "codex-invocations.jsonl").read_text().splitlines()]
        probe = next(record for record in seen if record["argv"][:2] == ["debug", "prompt-input"]
                     and 'default_permissions="agent_manager"' in record["argv"])
        self.assertTrue(any(arg.startswith("permissions.agent_manager.filesystem=")
                            for arg in probe["argv"]))

    def test_preflight_refuses_when_the_config_sandbox_mode_wins(self):
        # Regression guard: a CLI on which the -c default_permissions override
        # no longer beats a config sandbox_mode must not launch a manager. This
        # also proves the preflight really plants the hostile config (without
        # it, this fake's default report is workspace-write and ready).
        self.codex_cli(policy="ignores-overrides")
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIn("danger-full-access", result["reason"])
        self.assertIn("sandbox_mode", result["reason"])

    def test_preflight_refuses_undecodable_policy_probe(self):
        self.codex_cli(policy="opaque")
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIn("prompt-input", result["reason"])

    def test_preflight_refuses_a_failing_policy_probe(self):
        # default_permissions without any filesystem table fails like the real
        # CLI (measured: the sandbox helper errors), so a probe assembly that
        # drops the table is refused rather than silently trusted.
        from agent_harness import providers as providers_module
        self.codex_cli()
        with mock.patch.object(providers_module, "manager_surface_overrides",
                               lambda: ["-c", 'default_permissions="agent_manager"']):
            result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIn("prompt-input", result["reason"])

    def test_invoke_gate_honours_the_surface_overrides_patch_point(self):
        # The readiness gate inside invoke must probe with the same
        # -c/--disable set manager_tool_preflight uses: patching this module's
        # manager_surface_overrides changes invoke's verdict too, and the
        # model launch never runs when the patched probe refuses.
        from agent_harness import providers as providers_module
        self.codex_cli()
        with mock.patch.object(providers_module, "manager_surface_overrides",
                               lambda: ["-c", 'default_permissions="agent_manager"']):
            with self.assertRaises(ProviderError) as caught:
                self.manager("codex")
        self.assertIn("Refusing to launch the codex manager", str(caught.exception))
        self.assertIn("prompt-input", str(caught.exception))
        seen = [json.loads(line) for line in
                (self.root / 'codex-invocations.jsonl').read_text().splitlines()]
        self.assertEqual([record["argv"][0] for record in seen],
                         ["--version", "features", "debug"])

    def test_manager_tool_preflight_readies_the_installed_backend(self):
        self.codex_cli()
        result = self.provider.manager_tool_preflight("codex")
        self.assertEqual(result, {"ready": True, "version": "0.166.0",
                                  "execution_backend": "code_mode_host", "reason": ""})
        seen = [json.loads(line) for line in
                (self.root / "codex-invocations.jsonl").read_text().splitlines()]
        self.assertEqual([record["argv"][:2] for record in seen],
                         [["--version"], ["features", "list"], ["debug", "prompt-input"]])
        # The listing measures the manager's own feature overrides: the backend
        # stays enabled because the manager no longer disables it, while the
        # unrelated caps the launch disables are exactly the ones listed.
        overrides = {seen[1]["argv"][i + 1] for i, arg in enumerate(seen[1]["argv"])
                     if arg == "--disable"}
        self.assertEqual(overrides, set(MANAGER_DISABLED))
        self.assertIn("multi_agent", overrides)
        self.assertNotIn("code_mode_host", overrides)
        # The fixture reports effective state, not defaults: the same --disable
        # flag the old command used really turns the backend row off, so the
        # ready verdict above is earned under the manager's own overrides.
        import subprocess as sp
        listing = sp.run([str(self.cfg.codex_bin), "features", "list",
                          "--disable", "code_mode_host"],
                         capture_output=True, text=True).stdout
        self.assertIn("code_mode_host stable false", listing)

    def test_manager_preflight_is_isolated_and_cleans_owned_scratch(self):
        self.codex_cli()
        with unittest.mock.patch.dict(os.environ, CODEX_HOME=str(self.root / "ambient-home")):
            result = self.provider.manager_tool_preflight("codex")
            self.assertTrue(result["ready"])
        seen = [json.loads(line) for line in
                (self.root / "codex-invocations.jsonl").read_text().splitlines()]
        ambient = str(self.root / "ambient-home")
        for record in seen:
            home = Path(record["CODEX_HOME"])
            self.assertTrue(home.is_relative_to(self.store.root), record)
            self.assertTrue(Path(record["cwd"]).is_relative_to(self.store.root), record)
            self.assertNotEqual(str(home), ambient)
            # Owned scratch only: the isolated home is gone once the probe ends.
            self.assertFalse(home.parent.exists(), record)

    def test_manager_preflight_reports_absent_execution_backend(self):
        features = [row for row in self.CODEX_FEATURES if row[0] != "code_mode_host"]
        self.codex_cli(features=features)
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertEqual(result["version"], "0.166.0")
        self.assertIsNone(result["execution_backend"])
        self.assertIn("code_mode_host", result["reason"])
        self.assertIn("codex-cli", result["reason"])

    def test_manager_preflight_reports_not_enabled_execution_backend(self):
        features = [row if row[0] != "code_mode_host" else ("code_mode_host", "stable", "false")
                    for row in self.CODEX_FEATURES]
        self.codex_cli(features=features)
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertEqual(result["version"], "0.166.0")
        self.assertIsNone(result["execution_backend"])
        self.assertIn("code_mode_host", result["reason"])
        self.assertIn("not enabled", result["reason"])

    def test_manager_preflight_rejects_failed_metadata_probe(self):
        self.executable("import sys\n"
                        "if sys.argv[1:] == ['--version']:\n"
                        "    print('codex-cli 0.166.0')\n"
                        "else:\n"
                        "    sys.stderr.write('features are unavailable')\n"
                        "    sys.exit(3)\n")
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIsNone(result["execution_backend"])
        self.assertIn("features", result["reason"])
        self.assertIn("unavailable", result["reason"])

    def test_manager_preflight_rejects_undecodable_metadata_output(self):
        # Zero exit, but neither the version nor the listing is recognisable.
        self.executable("import sys\n"
                        "if sys.argv[1:] == ['--version']:\n"
                        "    print('codex-cli 0.166.0')\n"
                        "else:\n"
                        "    print('shell_tool is fine')\n"
                        "    print('ask me tomorrow')\n")
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIsNone(result["execution_backend"])
        self.assertIn("features", result["reason"].lower())
        self.executable("print('not a codex build')\n")
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIsNone(result["version"])
        self.assertIn("version", result["reason"].lower())

    def test_manager_preflight_reports_missing_binary(self):
        self.cfg.codex_bin = str(self.root / "absent-codex")
        result = self.provider.manager_tool_preflight("codex")
        self.assertFalse(result["ready"])
        self.assertIsNone(result["version"])
        self.assertIsNone(result["execution_backend"])
        self.assertIn("absent-codex", result["reason"])

    def test_preflight_qualifies_codex_only(self):
        # Claude managers keep their existing launch path: no Codex preflight.
        with self.assertRaises(ProviderError):
            self.provider.manager_tool_preflight("claude")
        with self.assertRaises(ProviderError):
            self.provider.manager_tool_preflight("zai")

    def test_unready_codex_manager_refuses_before_model_launch(self):
        features = [row for row in self.CODEX_FEATURES if row[0] != "code_mode_host"]
        launched = self.root / "model-launched.txt"
        self.codex_cli(features=features, exec_body=textwrap.dedent(f"""
            open({str(launched)!r}, 'w').write('launched')
            import sys
            sys.stdin.read()
            from pathlib import Path
            Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('{{"ok":true}}')
            print(json.dumps({{"type": "turn.completed"}}))
            """))
        with self.assertRaises(ProviderError) as caught:
            self.manager("codex")
        message = str(caught.exception)
        self.assertIn("Refusing to launch", message)
        self.assertIn("code_mode_host", message)
        self.assertIn("no manager fallback", message)
        # Metadata probes ran, but the model launch never did.
        seen = [json.loads(line) for line in
                (self.root / "codex-invocations.jsonl").read_text().splitlines()]
        self.assertEqual([record["argv"][:2] for record in seen],
                         [["--version"], ["features", "list"]])
        self.assertFalse(launched.exists())
        events = self.store.root / "events.jsonl"
        self.assertNotIn("call_started", events.read_text() if events.exists() else "")

    @unittest.skipUnless(Path("/usr/bin/sandbox-exec").exists(), "macOS Seatbelt required")
    def test_claude_manager_is_confined_and_reports_denials(self):
        # The supervisor command runs under a real sandbox-exec -f profile,
        # which cannot nest inside a controller sandbox (AM-010).
        host_only.skip_unless_outer_host(
            self, why="the supervisor command runs under a real sandbox-exec profile")
        with tempfile.TemporaryDirectory() as elsewhere:
            outside = Path(elsewhere).resolve() / "escaped.txt"
            denial = {"tool_name": "Write", "tool_input": {"file_path": str(outside)}}
            self.executable(f'''
import json, os, sys
sys.stdin.read()
open("inside.txt", "w").write("ok")
try:
    open({str(outside)!r}, "w").write("x")
except OSError:
    pass
json.dump({{"env": {{k: os.environ.get(k) for k in ("CLAUDE_CODE_TMPDIR", "AGENT_MANAGER_JOB", "CLAUDECODE")}}}},
          open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w"))
print(json.dumps({{"type": "result", "is_error": False, "result": "done", "permission_denials": [{denial!r}]}}))
''')
            os.environ["CLAUDECODE"] = "1"
            try:
                self.assertEqual(self.manager("claude"), "done")
            finally:
                os.environ.pop("CLAUDECODE")
            self.assertTrue((self.root / "inside.txt").exists())
            self.assertFalse(outside.exists())
        self.assertEqual(self.provider.last_denials, [denial])
        seen = json.loads((self.root / "scratch" / "seen.json").read_text())["env"]
        self.assertEqual(seen, {"CLAUDE_CODE_TMPDIR": str(self.root / "scratch"), "AGENT_MANAGER_JOB": "job1",
                                "CLAUDECODE": None})

    def test_manager_runtimes_cannot_run_worker_calls(self):
        # Item 4b-7, refined by item 8c-1: even now that claude carries the
        # worker role, the legacy façade never launches worker calls — the
        # worker runtimes (pi, jcode, codex and claude) launch through their
        # own adapters, and the façade's refusal names that path.
        for provider in ("codex", "claude"):
            with self.assertRaisesRegex(ProviderError,
                                        "worker calls launch through the worker"):
                self.provider.command(provider, "worker", "high", self.root,
                                      self.root / "out", None)


class ZaiResetTests(unittest.TestCase):
    """AM-014: Z.ai's 1310 exhaustion body reports a local-time reset (2026-11-01).

    Only provider-reported errors are classified; Z.ai prints the reset in the
    profile's wall-clock zone, so every provider path supplies cfg.timezone."""

    # The body Z.ai returned to the scripted 429 probe (bug report AM-014).
    EXACT_1310 = ('{"error": {"code": "1310", "message": "Weekly/Monthly Limit Exhausted. '
                  'Your limit will reset at 2026-11-01 00:00:00"}}')
    SHANGHAI = 1793462400  # 2026-11-01T00:00:00+08:00
    BERLIN = 1793487600    # 2026-11-01T00:00:00+01:00 (CET)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'runtime')
        self.cfg = Config()
        self.provider = CLIProviders(self.cfg, self.store)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def executable(self, body):
        path = self.root / 'fake_cli'
        path.write_text('#!/usr/bin/env python3\n' + body)
        path.chmod(0o700)
        self.cfg.pi_bin = str(path)
        return path

    def pi_event(self, stop="stop", error=None, text='{"ok":true}'):
        return {"type": "agent_end", "willRetry": False, "messages": [{
            "role": "assistant", "provider": "zai", "model": "glm-5.3",
            "stopReason": stop, "errorMessage": error,
            "content": [{"type": "text", "text": text}]}]}

    def body(self, message):
        return json.dumps({"error": {"code": "1310", "message": message}})

    def test_exact_1310_body_is_exhausted_with_local_reset(self):
        for zone, expected in (("Asia/Shanghai", self.SHANGHAI), ("Europe/Berlin", self.BERLIN)):
            failure = error_from(self.EXACT_1310, timezone=zone)
            self.assertTrue(failure.exhausted, zone)
            self.assertFalse(failure.transient, zone)
            self.assertEqual(failure.reset_at, expected, zone)

    def test_5_hour_1308_body_reads_its_local_reset(self):
        # Seen 2026-11-23 (6c-2 call fd2580ffabef): the 5-hour limit is code 1308;
        # its reset was ignored and a 30-minute retry delay used instead.
        body = ('429: {"code":"1308","message":"Usage limit reached for 5 hour. '
                'Your limit will reset at 2026-11-01 00:00:00"}')
        failure = error_from(body, timezone="Asia/Shanghai")
        self.assertTrue(failure.exhausted)
        self.assertEqual(failure.reset_at, self.SHANGHAI)

    def test_1310_without_usable_reset_stays_none(self):
        # No reset sentence, a date Z.ai never sends, an impossible date, and a
        # date that only looks right: none may crash or be fabricated.
        for message in ("Weekly/Monthly Limit Exhausted.",
                        "Weekly/Monthly Limit Exhausted. Your limit will reset at next Tuesday",
                        "Your limit will reset at 2026-13-45 99:99:99",
                        "Your limit will reset at 2026-02-30 00:00:00"):
            failure = error_from(self.body(message), timezone="Asia/Shanghai")
            self.assertTrue(failure.exhausted, message)
            self.assertIsNone(failure.reset_at, message)

    def test_epoch_reset_fields_still_win_without_a_timezone_argument(self):
        # Direct, pre-AM-014 calls keep their meaning; the epoch field outranks
        # a wall-clock sentence, and a bare 1310 without a zone defaults to UTC.
        mixed = self.EXACT_1310[:-2] + ', "resetsAt": 1900000000}}'
        self.assertEqual(error_from(mixed, timezone="Asia/Shanghai").reset_at, 1900000000)
        self.assertEqual(error_from('{"resets_at":1900000000}').reset_at, 1900000000)
        self.assertEqual(error_from(self.EXACT_1310).reset_at, 1793491200)

    def test_other_429s_and_unconfirmed_codes_keep_today_s_classification(self):
        # 1302 is Z.ai's suspected concurrency code, but without primary evidence
        # its meaning is not inferred: no limit wording means not exhausted.
        self.assertTrue(error_from("429 Too Many Requests").exhausted)
        self.assertIsNone(error_from("429 Too Many Requests").reset_at)
        concurrency = error_from('{"error": {"code": "1302", '
                                 '"message": "Concurrent request limit reached"}}',
                                 timezone="Asia/Shanghai")
        self.assertFalse(concurrency.exhausted)
        self.assertIsNone(concurrency.reset_at)
        denied = error_from("Invalid model or authentication failure")
        self.assertFalse(denied.exhausted)

    def test_pi_reported_1310_is_exhausted_with_configured_reset(self):
        event = self.pi_event(stop="error", error=self.EXACT_1310)
        with self.assertRaises(ProviderError) as caught:
            self.provider.pi_answer(json.dumps(event), "", 1, "glm-5.3",
                                    timezone="Europe/Berlin")
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(caught.exception.reset_at, self.BERLIN)
        # A caller that passes no zone keeps working (documented UTC default).
        with self.assertRaises(ProviderError) as caught:
            self.provider.pi_answer(json.dumps(event), "", 1, "glm-5.3")
        self.assertEqual(caught.exception.reset_at, 1793491200)

    def test_successful_pi_content_quoting_1310_is_not_exhaustion(self):
        # The worker's own files and tool output may quote Z.ai's error body; a
        # finished assistant report stays a success whatever it mentions.
        content = "the provider answers " + self.EXACT_1310
        lines = [{"type": "tool_execution_end", "toolCallId": "1", "toolName": "read",
                  "result": {"content": [{"type": "text", "text": content}]}},
                 self.pi_event(text="done")]
        raw = "\n".join(json.dumps(line) for line in lines) + "\n"
        self.assertEqual(self.provider.pi_answer(raw, "", 0, "glm-5.3",
                                                 timezone="Asia/Shanghai"), "done")
        with self.assertRaises(ProviderError):
            # The same text is only a verdict when Pi itself reports it as the error.
            self.provider.pi_answer(json.dumps(self.pi_event(stop="error", error=content)),
                                    "", 1, "glm-5.3", timezone="Asia/Shanghai")

    def test_invoke_supplies_the_profile_timezone(self):
        self.cfg.timezone = "Europe/Berlin"
        event = self.pi_event(stop="error", error=self.EXACT_1310)
        self.executable("import sys\nsys.stdin.read()\n"
                        + "print(" + repr(json.dumps(event)) + ")\n")
        with self.assertRaises(ProviderError) as caught:
            self.provider.invoke("zai", "worker", "high", "work", self.root)
        self.assertTrue(caught.exception.exhausted)
        self.assertEqual(caught.exception.reset_at, self.BERLIN)


if __name__ == '__main__':
    unittest.main()
