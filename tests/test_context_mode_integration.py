"""Stage 5 Task 6b: manager output through Context Mode, without weakening
guards or evidence.

Four angles, all offline and hermetic:

- `test_context_mode_query_preserves_source_reference`: a REAL `worker
  show` digest (recorded call files, the production digest builders) is
  indexed through Context Mode's own MCP server from the local checkout
  (commit 157464a3) when it can run offline, and the returned search
  snippet still names its source on every evidence line. The server is
  driven over stdio with a temp HOME (its index lives under
  ~/.context-mode), so nothing of the user's is read or written; when the
  checkout or a node runtime is unavailable the same reference invariant is
  asserted on the digest text alone.
- `test_wrapped_commands_keep_existing_git_and_edit_guards`: Context Mode's
  command-running tools (ctx_execute language "shell", ctx_batch) run
  commands the Bash matcher never sees; the real standalone hook denies a
  wrapped `git stash` / `git reset --hard` / foreground `worker wait` poll
  exactly like the same command through Bash, a non-shell payload passes,
  and the hook stays one JSON object, stdlib-only and inside its time bound
  under /usr/bin/python3 -I.
- the install/uninstall round trip with the new Context Mode matcher groups
  for both hosts (marker-scoped, foreign entries untouched).
- profile resolution with Context Mode enabled, disabled and missing, all
  against SYNTHETIC host configuration files (never the real ~/.claude or
  ~/.codex): tool names, plugin source path and commit, and headless
  availability per host, as a visible line and never an error.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_harness.config import Config
from tests.profile_fixtures import LegacyConfig
from agent_harness.store import Store
from agent_harness.worker import WorkerCalls
from tests.context_test import hook_env

#: The local Context Mode checkout the manager hosts run as a plugin (Stage 5
#: Task 6b spec). Tests read it; they never write it and never touch a network.
CONTEXT_MODE_CHECKOUT = Path(os.environ.get(
    "AGENT_MANAGER_CONTEXT_MODE_CHECKOUT",
    str(Path.home() / "Harness/GhClonedTools/context-mode")))
CONTEXT_MODE_SERVER = CONTEXT_MODE_CHECKOUT / "plugins" / "claude-code" / "server.mjs"

#: The exact tool names each host exposes for the plugin's command runners,
#: verified offline (Stage 5 Task 6b): Claude Code prefixes plugin MCP tools
#: mcp__plugin_<plugin>_<server>__<tool> — the installed claude binary's own
#: plugin allow rules spell them mcp__plugin_claude-test_browser__... — and
#: codex-cli 0.166.0 keeps standard mcp__<server>__<tool> ids for
#: plugin-provided MCP tools (its own usage text, read from the binary).
CLAUDE_CTX_EXECUTE = "mcp__plugin_context-mode_context-mode__ctx_execute"
CLAUDE_CTX_BATCH = "mcp__plugin_context-mode_context-mode__ctx_batch"
CODEX_CTX_EXECUTE = "mcp__context-mode__ctx_execute"
CODEX_CTX_BATCH = "mcp__context-mode__ctx_batch"

#: Every digest line that states a check result, a failure tail or report
#: content is evidence a manager may quote standalone: it must carry its
#: source reference (the call id or a file path) on the line itself.
EVIDENCE_LINE = re.compile(r"^(?:PASS|FAIL|TIMEOUT)\b|^\s{2,}\S")

SYSTEM_PYTHON = "/usr/bin/python3"
HOOK_SOURCE = Path(__file__).resolve().parents[1] / "skills" / "trypulacion" / "bin" / "trypulacion-hook"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True, timeout=60).stdout.strip()


def carries_reference(line, call_id):
    """Whether one digest evidence line names its source (call id or path)."""
    return call_id in line or "/" in line


# -- a real `worker show` digest, indexed through Context Mode ---------------

class ContextModeServer:
    """Context Mode's own MCP server from the local checkout, driven over
    stdio: the offline qualification plus ctx_index/ctx_search. Everything it
    touches lives under the temp HOME and project directory it is given."""

    def __init__(self, home, project):
        self.home, self.project = home, project
        self.proc = None
        self._next_id = 1

    @classmethod
    def qualified(cls, home, project):
        """The running server, or None when it cannot run offline here (no
        node runtime, no local checkout, or a failed handshake)."""
        node = shutil.which("node")
        if node is None or not CONTEXT_MODE_SERVER.is_file():
            return None
        server = cls(home, project)
        try:
            server._start(node)
            return server
        except (OSError, ValueError, TimeoutError):
            server.close()
            return None

    def _start(self, node, timeout=15.0):
        self.proc = subprocess.Popen(
            [node, str(CONTEXT_MODE_SERVER), "--agent", "codex"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=str(self.project),
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                 "TMPDIR": str(self.home)})
        self.call({"jsonrpc": "2.0", "id": self._next_id, "method": "initialize",
                   "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "agent-manager-test", "version": "1"}}},
                  timeout)
        self.notify({"method": "notifications/initialized"})

    def _send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def _recv(self, timeout):
        import selectors
        selector = selectors.DefaultSelector()
        selector.register(self.proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if selector.select(max(0.0, deadline - time.monotonic())):
                    line = self.proc.stdout.readline()
                    if line.strip():
                        return json.loads(line)
        finally:
            selector.close()
        raise TimeoutError("context-mode server did not answer")

    def call(self, message, timeout=15.0):
        self._send(message)
        while True:
            answer = self._recv(timeout)
            if answer.get("id") == message.get("id"):
                if "error" in answer:
                    raise ValueError(f"context-mode error: {answer['error']}")
                return answer.get("result") or {}

    def notify(self, message):
        self._send(message)

    def tool(self, name, arguments):
        self._next_id += 1
        result = self.call({"jsonrpc": "2.0", "id": self._next_id,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}})
        texts = [item.get("text", "") for item in result.get("content") or []
                 if isinstance(item, dict)]
        return "\n".join(texts)

    def close(self):
        if self.proc is not None:
            proc, self.proc = self.proc, None
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            for pipe in (proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass


class ShowDigestTestCase(unittest.TestCase):
    """A recorded worker call (the production digest path) in a temp world."""

    BASE, AFTER = "b" * 40, "c" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctxmode-digest-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.invalid")
        (self.repo / "README.md").write_text("x\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")
        self.home = self.root / "home"
        self.home.mkdir()
        LegacyConfig(profile="manager").save(self.home / "config.json")
        self.store = Store(self.home / ".runtime")
        self.workers = WorkerCalls(Config.load(self.home / "config.json"), self.store, self.home)
        self.addCleanup(self.store.db.close)

    def record(self, call_id, checks, report):
        """A finished call record exactly as the detached runner leaves it."""
        call_dir = self.store.root / "calls" / call_id
        call_dir.mkdir(parents=True)
        (call_dir / "call.json").write_text(json.dumps(
            {"call_id": call_id, "folder": str(self.repo),
             "stage": {"title": "Context Mode evidence", "task": "t", "acceptance": "a",
                       "checks": [item["command"] for item in checks]},
             "tools": ["read", "bash"], "writable_paths": [], "cwd": str(self.repo),
             "base": self.BASE, "created_at": time.time()}))
        self.workers.write_status(
            call_dir, state="finished", created_at=time.time(), report=json.dumps(report),
            harness_checks=checks, checks_passed=all(item["passed"] for item in checks),
            after=self.AFTER, changed=" 2 files changed, 3 insertions(+)",
            finished_at=time.time())
        return call_id

    @staticmethod
    def many_checks(count=90):
        """Enough real-shaped harness checks that Context Mode's indexer must
        split the digest into several chunks (MAX_CHUNK_BYTES is 4096 in the
        checkout), so a returned snippet is NOT the whole digest."""
        checks = []
        for index in range(count):
            passed = index != count - 2
            checks.append({"command": f"python3 -m unittest tests.test_mod{index:03d}",
                           "exit_code": 0 if passed else 1, "passed": passed,
                           "timed_out": False, "seconds": 0.4,
                           "tail": "" if passed else
                           f"tests.test_mod{index:03d}: AssertionError: boom"})
        return checks

    @staticmethod
    def worker_report():
        return {"summary": "Implemented the stage end to end", "complete": True,
                "status": "done", "risks": "none", "questions": ["Which spec?"],
                "checks": [{"command": "cat out.txt", "passed": True, "evidence": "ok"}]}


class SourceReferenceTests(ShowDigestTestCase):

    def test_context_mode_query_preserves_source_reference(self):
        call_id = "aabb44556677"
        digest = self.workers.show(self.record(call_id, self.many_checks(), self.worker_report()))
        # The invariant, checked on the digest itself first (also the fallback
        # when Context Mode's server cannot run offline here): every evidence
        # line carries its source reference.
        for line in digest.splitlines():
            if EVIDENCE_LINE.match(line):
                self.assertTrue(carries_reference(line, call_id),
                                f"evidence line without a source reference: {line!r}")
        server = ContextModeServer.qualified(self.root / "ctx-home", self.repo)
        if server is None:
            print("context-mode server not runnable offline; digest-text invariant only",
                  file=sys.stderr)
            return
        self.addCleanup(server.close)
        indexed = server.tool("ctx_index", {"content": digest,
                                            "source": f"worker show {call_id}"})
        self.assertIn("Indexed", indexed)
        for query in ("test_mod088 exit", "summary Implemented", "AssertionError boom"):
            with self.subTest(query=query):
                reply = server.tool("ctx_search", {"queries": [query], "scope": "worktree"})
                self.assertIn(f"worker show {call_id}", reply)  # the source label survives
                snippets = [line for line in reply.splitlines()
                            if EVIDENCE_LINE.match(line)]
                self.assertTrue(snippets, f"no evidence snippet for {query!r}: {reply!r}")
                for line in snippets:
                    self.assertTrue(carries_reference(line, call_id),
                                    f"snippet line lost its source: {line!r}")


# -- wrapped commands keep the existing guards ---------------------------------

class HookGuardTestCase(unittest.TestCase):
    """The scratch checkout layout and harness repository the hook expects,
    like tests/test_hooks.py: the real script, run exactly as the hosts run
    installed hooks, under a scratch HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctxmode-hook-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.checkout = self.root / "checkout"
        bin_dir = self.checkout / "skills" / "trypulacion" / "bin"
        bin_dir.mkdir(parents=True)
        self.script = bin_dir / "trypulacion-hook"
        shutil.copy2(HOOK_SOURCE, self.script)
        self.launcher = bin_dir / "trypulacion"
        self.runtime = self.checkout / "manager" / ".runtime"
        (self.runtime / "locks").mkdir(parents=True)
        (self.runtime.parent / "config.json").write_text("{}\n")
        (self.runtime / "calls").mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / ".trypulacion").mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        # A running worker call, so the edit guard has something to guard.
        self.call_id = "abc123def456"
        call_dir = self.runtime / "calls" / self.call_id
        call_dir.mkdir()
        (call_dir / "call.json").write_text(json.dumps(
            {"id": self.call_id, "folder": str(self.repo), "created_at": time.time(),
             "stage": {"title": "Probe"}}))
        (call_dir / "status.json").write_text(json.dumps(
            {"created_at": time.time(), "state": "running", "runner_pid": os.getpid()}))
        key = hashlib.sha256(str(self.repo).encode()).hexdigest()[:16]
        (self.runtime / "locks" / f"{key}.lock").write_text(json.dumps(
            {"holder": self.call_id, "repository": str(self.repo), "since": time.time()}))

    def run_hook(self, host, event, payload):
        started = time.monotonic()
        proc = subprocess.run(
            [SYSTEM_PYTHON, "-I", str(self.script), "--host", host, event],
            input=json.dumps(payload), text=True, capture_output=True, timeout=60,
            cwd=str(self.root), env=hook_env(self.home))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout, time.monotonic() - started

    def pretool(self, host, tool_name, tool_input):
        out, _ = self.run_hook(host, "PreToolUse",
                               {"cwd": str(self.repo), "tool_name": tool_name,
                                "tool_input": tool_input})
        return out

    def test_shell_reaching_languages_keep_the_git_and_wait_guards(self):
        """Review 59821c5c09f5: Context Mode's language schema is
        z.enum(EXEC_LANGUAGES).or(z.string()) — any PATH runtime — and a
        runtime language runs [runtime, "-c", code], so only the known
        non-shell interpreters are exempt; everything else (and a missing or
        non-string language) must hit the same guards as Bash."""
        wait = f"{self.launcher} worker wait {self.call_id} --timeout 25"
        for host, execute in (("claude", CLAUDE_CTX_EXECUTE),
                              ("codex", CODEX_CTX_EXECUTE)):
            with self.subTest(host=host):
                for language in ("bash", "sh", "Shell", "powershell", "pwsh",
                                 "some-unknown-runtime", ""):
                    for command in ("git stash", "git reset --hard"):
                        with self.subTest(language=language or "<empty>", command=command):
                            wrapped = self.pretool(host, execute,
                                                   {"language": language, "code": command})
                            direct = self.pretool(host, "Bash", {"command": command})
                            self.assertEqual(self.one_object(wrapped), self.one_object(direct),
                                             f"{command!r} as {language!r} must deny like Bash")
                            self.assertIn("Refused the Git write", wrapped)
                # A missing language, and a non-string language, are
                # shell-reaching too (the conservative direction).
                for payload in ({"code": "git stash"},
                                {"language": 7, "code": "git stash"},
                                {"language": None, "code": "git stash"}):
                    with self.subTest(payload=payload):
                        wrapped = self.pretool(host, execute, payload)
                        self.assertIn("Refused the Git write", wrapped)
                # The known non-shell interpreters (case-insensitive,
                # whitespace-trimmed) pass: guard rails only, the write
                # sandbox is the boundary.
                for language in ("python", "Python", " PYTHON ", "javascript",
                                 "JavaScript", "typescript", " TypeScript "):
                    with self.subTest(exempt=language):
                        self.assertEqual(
                            self.pretool(host, execute,
                                         {"language": language, "code": "git stash"}), "")
                # A foreground wait poll through a shell-family language gets
                # the SAME wait-guard decision as through Bash (Claude denies
                # with the one-background-wait redirect; Codex stays silent).
                wrapped = self.pretool(host, execute, {"language": "bash", "code": wait})
                direct = self.pretool(host, "Bash", {"command": wait})
                self.assertEqual(self.one_object(wrapped), self.one_object(direct))
        # Context Mode's own schema carries `background: boolean`
        # (src/core/tools/execute.ts): a background wait through ctx_execute
        # is exempt exactly like Bash's run_in_background — and the exemption
        # is scoped per tool (Task 6b review carry-over): Context Mode's field
        # is `background`, Bash's is run_in_background, and neither tool
        # honors the other's field name. A ctx_execute payload claiming
        # Bash's run_in_background is a foreground poll and is denied.
        out = self.pretool("claude", CLAUDE_CTX_EXECUTE,
                           {"language": "bash", "code": wait, "background": True})
        self.assertIsNone(self.one_object(out))
        denied = self.pretool("claude", CLAUDE_CTX_EXECUTE,
                              {"language": "bash", "code": wait, "run_in_background": True})
        self.assertIsNotNone(self.one_object(denied))
        self.assertEqual(self.one_object(denied)["permissionDecision"], "deny")
        # ctx_batch carries the same `background` field: it exempts there too.
        batched = self.pretool("claude", CLAUDE_CTX_BATCH,
                               {"commands": [wait], "background": True})
        self.assertIsNone(self.one_object(batched))

    def pretool_seconds(self, host, tool_name, tool_input):
        _, seconds = self.run_hook(host, "PreToolUse",
                                   {"cwd": str(self.repo), "tool_name": tool_name,
                                    "tool_input": tool_input})
        return seconds

    def one_object(self, out):
        lines = [line for line in out.splitlines() if line.strip()]
        self.assertLessEqual(len(lines), 1, f"the hook prints at most one JSON object: {out!r}")
        return json.loads(lines[0])["hookSpecificOutput"] if lines else None


class WrappedCommandGuardTests(HookGuardTestCase):

    def test_wrapped_commands_keep_existing_git_and_edit_guards(self):
        wait = f"{self.launcher} worker wait {self.call_id} --timeout 25"
        for host, execute, batch in (("claude", CLAUDE_CTX_EXECUTE, CLAUDE_CTX_BATCH),
                                     ("codex", CODEX_CTX_EXECUTE, CODEX_CTX_BATCH)):
            with self.subTest(host=host):
                # A wrapped Git write is denied EXACTLY like the same command
                # through Bash: same decision, same reason, one JSON object,
                # within the same time bound.
                for command in ("git stash", "git reset --hard", "git push origin main"):
                    with self.subTest(command=command):
                        wrapped = self.pretool(host, execute,
                                               {"language": "shell", "code": command})
                        direct = self.pretool(host, "Bash", {"command": command})
                        self.assertEqual(self.one_object(wrapped), self.one_object(direct),
                                         f"{command}: ctx_execute must deny like Bash")
                        self.assertIn("Refused the Git write", wrapped)
                        self.assertLess(self.pretool_seconds(
                            host, execute, {"language": "shell", "code": command}), 2.0)
                # A foreground worker-wait poll: the same decision as Bash
                # (Claude denies with the one-background-wait redirect; Codex
                # teaches it instead and stays silent).
                wrapped = self.pretool(host, execute, {"language": "shell", "code": wait})
                direct = self.pretool(host, "Bash", {"command": wait})
                self.assertEqual(self.one_object(wrapped), self.one_object(direct))
                # Every command of a batch is guarded.
                out = self.pretool(host, batch,
                                   {"commands": ["git status --porcelain", "git clean -fdx"],
                                    "queries": ["status"]})
                denial = self.one_object(out)
                self.assertIsNotNone(denial)
                self.assertEqual(denial["permissionDecision"], "deny")
                self.assertIn("Refused the Git write 'clean'",
                              denial["permissionDecisionReason"])
                # A non-shell language passes: the guards are rails, the write
                # sandbox is the boundary (docs/INTEGRATIONS.md).
                self.assertEqual(
                    self.pretool(host, execute, {"language": "python", "code": "print(1)"}),
                    "")
                # Non-command-running Context Mode tools are not Bash-equivalents.
                self.assertEqual(
                    self.pretool(host, execute.replace("ctx_execute", "ctx_search"),
                                 {"queries": ["x"]}), "")
        # The edit guard itself is unchanged: an edit tool on the busy
        # repository is still denied, and a shell write through ctx_execute is
        # outside the edit-tool matcher by design (the documented shortcut).
        out = self.pretool("claude", "Edit", {"file_path": f"{self.repo}/a.py"})
        self.assertEqual(self.one_object(out)["permissionDecision"], "deny")
        self.assertEqual(
            self.pretool("claude", CLAUDE_CTX_EXECUTE,
                         {"language": "shell", "code": f"echo hi > {self.repo}/a.py"}), "")


# -- install/uninstall round trip with the new groups -------------------------

class HookGroupTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctxmode-install-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.script = Path(self.tmp.name) / "checkout" / "skills" / "trypulacion" / "bin" / "trypulacion-hook"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("#!/usr/bin/python3\n")
        self.job = os.environ.pop("AGENT_MANAGER_JOB", None)

    def tearDown(self):
        if self.job is not None:
            os.environ["AGENT_MANAGER_JOB"] = self.job

    def marked(self, path):
        data = json.loads(Path(path).read_text())
        found = []
        for groups in data.get("hooks", {}).values():
            for group in groups:
                for handler in group.get("hooks", []):
                    if "trypulacion-hook-form=1" in handler.get("command", ""):
                        found.append((group.get("matcher"), handler["command"]))
        return found, data

    def test_round_trip_with_the_context_mode_groups(self):
        from agent_harness import hook_install
        files = [("claude", self.home / ".claude" / "settings.json"),
                 ("codex", self.home / ".codex" / "hooks.json")]
        expected_tools = {"claude": (CLAUDE_CTX_EXECUTE, CLAUDE_CTX_BATCH),
                          "codex": (CODEX_CTX_EXECUTE, CODEX_CTX_BATCH)}
        for host, _ in files:  # the groups exist for both hosts, before any file does
            groups = hook_install.hook_groups(host)
            matchers = [matcher for event, matcher in groups if event == "PreToolUse"]
            for tool in expected_tools[host]:
                self.assertTrue(any(tool in matcher for matcher in matchers),
                                f"{host}: no PreToolUse matcher covers {tool}")
        results = hook_install.install_hooks(files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["installed", "installed"])
        for host, path in files:
            with self.subTest(host=host):
                found, data = self.marked(path)
                matchers = [matcher for matcher, _ in found]
                for tool in expected_tools[host]:
                    self.assertTrue(any(tool in matcher for matcher in matchers),
                                    f"{tool} not covered by any installed matcher")
                self.assertEqual(len(found), len(hook_install.hook_groups(host)))
                # exactly one group carries the Context Mode matcher
                self.assertEqual(sum(1 for m in matchers if "context-mode" in m), 1)
        results = hook_install.uninstall_hooks(files, script=self.script)
        self.assertEqual([r["action"] for r in results], ["removed", "removed"])
        for host, path in files:
            with self.subTest(host=host, step="uninstall"):
                found, data = self.marked(path)
                self.assertEqual(found, [])
                self.assertEqual(data.get("hooks"), {})


# -- profile resolution: enabled, disabled, missing ---------------------------

CONTEXT_MODE_ALL_TOOLS = {
    "claude": ["mcp__plugin_context-mode_context-mode__" + tool
               for tool in ("ctx_execute", "ctx_batch", "ctx_index", "ctx_search",
                            "ctx_resume", "ctx_stats", "ctx_doctor", "ctx_upgrade",
                            "ctx_purge")],
    "codex": ["mcp__context-mode__" + tool
              for tool in ("ctx_execute", "ctx_batch", "ctx_index", "ctx_search",
                           "ctx_resume", "ctx_stats", "ctx_doctor", "ctx_upgrade",
                           "ctx_purge")],
}


class ProfileWorldTestCase(unittest.TestCase):
    """A synthetic host-configuration world (never the real ~/.codex or
    ~/.claude) with a fake plugin checkout whose commit is knowable."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ctxmode-profile-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "hostbin"
        self.bin.mkdir()
        for name, line in (("claude", "2.1.5 (Claude Code)"), ("codex", "codex-cli 0.166.0")):
            fake = self.bin / name
            fake.write_text(f"#!/bin/sh\necho {json.dumps(line)}\n")
            fake.chmod(0o755)
        self.codex_home = self.root / "codex-home"
        self.claude_dir = self.root / "claude-home"
        self.scratch = self.root / "scratch"
        self.sources = self.root / "sources"
        for path in (self.codex_home, self.claude_dir, self.scratch):
            path.mkdir()
        for key in ("superpowers", "ponytail"):
            (self.sources / key / "skills" / "x").mkdir(parents=True)
            (self.sources / key / "skills" / "x" / "SKILL.md").write_text(
                "---\nname: x\ndescription: fake\n---\nbody\n")
        self.pi_memory = self.sources / "pi_memory"
        self.pi_memory.mkdir()
        (self.pi_memory / "memory.db").write_text("{}\n")
        # A synthetic Context Mode plugin checkout: a real git repository so
        # the profile can resolve the commit offline.
        self.checkout = self.root / "context-mode"
        self.checkout.mkdir()
        (self.checkout / ".claude-plugin").mkdir()
        (self.checkout / ".claude-plugin" / "plugin.json").write_text(json.dumps(
            {"name": "context-mode", "version": "2.1.5",
             "mcpServers": {"context-mode": {"command": "node", "args": ["start.mjs"]}}}))
        git(self.checkout, "init", "-q", "-b", "main")
        git(self.checkout, "config", "user.name", "T")
        git(self.checkout, "config", "user.email", "t@example.invalid")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-qm", "synthetic plugin")
        self.commit = git(self.checkout, "rev-parse", "HEAD")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.invalid")
        (self.repo / "README.md").write_text("x\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")

    def cfg(self):
        return Config(integration_mode="superpowers",
                      integration_sources={
                          "ecc": str(self.sources / "ecc"),
                          "superpowers": str(self.sources / "superpowers"),
                          "ponytail": str(self.sources / "ponytail"),
                          "pi_memory": str(self.pi_memory)},
                      memory_dir=str(self.pi_memory),
                      scratch_dir=str(self.scratch))

    def env(self):
        # Task 3c: the closed claude-mem port keeps profile resolution's
        # worker-health probe hermetic (never the real worker on the host).
        from tests.test_claude_mem import closed_port
        return {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin",
                "CODEX_HOME": str(self.codex_home), "CLAUDE_CONFIG_DIR": str(self.claude_dir),
                "CLAUDE_MEM_WORKER_PORT": str(closed_port())}

    def resolve(self, host, mode="interactive"):
        import unittest.mock as mock
        from agent_harness import manager_profile
        with mock.patch.dict(os.environ, self.env(), clear=True):
            return manager_profile.resolve_profile(self.cfg(), host=host, mode=mode,
                                                   folder=self.repo)

    # -- synthetic host configurations -----------------------------------

    def enable_codex(self, enabled=True):
        (self.codex_home / "config.toml").write_text(
            '# synthetic host config\n'
            '[marketplaces.context-mode]\n'
            'source_type = "local"\n'
            f'source = "{self.checkout}"\n\n'
            '[plugins."context-mode@context-mode"]\n'
            f'enabled = {"true" if enabled else "false"}\n')

    def enable_claude(self, enabled=True):
        self.claude_dir.mkdir(exist_ok=True)
        (self.claude_dir / "settings.json").write_text(json.dumps(
            {"enabledPlugins": {"context-mode@context-mode": enabled}}))
        plugins = self.claude_dir / "plugins"
        plugins.mkdir(exist_ok=True)
        (plugins / "known_marketplaces.json").write_text(json.dumps(
            {"context-mode": {"source": {"source": "directory", "path": str(self.checkout)},
                              "installLocation": str(self.checkout)}}))
        (plugins / "installed_plugins.json").write_text(json.dumps(
            {"version": 2, "plugins": {"context-mode@context-mode": [
                {"scope": "user", "installPath": str(self.checkout), "version": "2.1.5",
                 "installedAt": "2026-01-01T00:00:00.000Z",
                 "lastUpdated": "2026-01-01T00:00:00.000Z",
                 "gitCommitSha": self.commit}]}}))


class ContextModeProfileTests(ProfileWorldTestCase):

    def test_enabled_resolves_tools_source_commit_and_headless_parity(self):
        self.enable_codex(True)
        self.enable_claude(True)
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                profile = self.resolve(host, "interactive")
                component = profile["context_mode"]
                self.assertTrue(component["enabled"])
                self.assertTrue(component["available_in_mode"], component)
                self.assertEqual(component["source_path"], str(self.checkout))
                self.assertEqual(component["commit"], self.commit)
                self.assertEqual(component["tools"], CONTEXT_MODE_ALL_TOOLS[host])
                entry = next(e for e in profile["integrations"] if e["id"] == "context_mode")
                self.assertEqual(entry["status"], "present")
                # Headless parity (Task 1c option A): Codex loads the user's
                # plugins; Claude's --restricted ignores the settings files
                # that carry enabledPlugins.
                headless = self.resolve(host, "headless")["context_mode"]
                if host == "codex":
                    self.assertTrue(headless["available_in_mode"], headless)
                    self.assertIn("option A", headless["mode_basis"])
                else:
                    self.assertFalse(headless["available_in_mode"], headless)
                    self.assertIn("--restricted", headless["mode_basis"])

    def test_disabled_is_a_visible_line_never_an_error(self):
        self.enable_codex(False)
        self.enable_claude(False)
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                profile = self.resolve(host, "headless")  # no exception
                component = profile["context_mode"]
                self.assertFalse(component["enabled"])
                self.assertFalse(component["available_in_mode"])
                self.assertIn("disabled", component["basis"].lower())
                self.assertEqual(profile["required_missing"], [])  # optional, never a hold

    def test_missing_reports_missing_and_still_resolves(self):
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                profile = self.resolve(host, "interactive")  # no configuration at all
                component = profile["context_mode"]
                self.assertFalse(component["enabled"])
                self.assertFalse(component["available_in_mode"])
                entry = next(e for e in profile["integrations"] if e["id"] == "context_mode")
                self.assertEqual(entry["status"], "missing")
                self.assertIn("context_mode",
                              {item["capability"] for item in profile["limitations"]})


if __name__ == "__main__":
    unittest.main()
