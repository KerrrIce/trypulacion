#!/usr/bin/env python3
"""A scripted fake codex CLI for the Codex *worker* runtime tests (item 4a).

It answers the offline metadata probes exactly like the manager-probe fake
(``fake_codex_probe.py``, codex-cli 0.166.0: ``--version``, ``features list``
honouring ``--disable``/``--enable``, and ``debug prompt-input`` rendering the
model-visible sandbox policy), and for a worker launch replays the measured
``--json`` event contract one Codex worker run uses:

- ``thread.started`` carrying the session id a ``codex exec resume`` needs,
- ``item.started``/``item.completed`` command_execution and file_change items
  (a rejected outside write is the documented denial shape: status
  ``rejected`` with "patch rejected: writing outside of the project"),
- the final ``agent_message`` item and ``turn.completed`` with token usage.

A ``mode`` file beside the binary selects success, a usage-limit failure or a
torn stream; every worker invocation records its argv, cwd, environment and
prompt under ``$TMPDIR/seen.json`` and appends to ``$FAKE_CODEX_WORKER_LOG``.

For the offline boundary probe (``doctor --sandbox``) the launch carries the
``model_providers.harness_probe`` ``-c`` overrides; the fake then performs the
scripted model round trips itself against that provider's local base_url
(the Responses wire API, streamed as SSE — codex-cli 0.166.0 accepts no
other, and the fake refuses ``wire_api = "chat"`` at config load exactly
like the real CLI, so a chat-pinned probe fails here instead of on the
host); the scripted events drive the two exec_command tool calls, and the
fake applies the writes the way the real CLI's permission profile would: a
path under ``--cd`` lands and reports a completed file_change, anything
else is refused with a rejected file_change and never written.
``FAKE_CODEX_WORKER_ESCAPE=1`` drops that refusal and performs both
writes, so the probe's fail-closed judgement can be proven.

It is test infrastructure, never a model endpoint: every byte of "model"
output is synthetic and localhost-only.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

# codex-cli 0.166.0's observed feature surface (the same table the manager
# probe fake serves; the worker launch disables the non-execution features).
FEATURES = {"code_mode_host": "stable", "shell_tool": "stable", "unified_exec": "stable",
            "multi_agent": "stable", "multi_agent_v2": "stable", "apps": "stable",
            "plugins": "stable", "hooks": "stable", "browser_use": "stable",
            "computer_use": "stable", "in_app_browser": "stable",
            "image_generation": "stable", "code_mode": "under development",
            "artifact": "stable", "goals": "stable", "view_image": "stable",
            "memories": "stable"}
VERSION = "codex-cli 0.166.0"

#: The one session id the fake worker reports (thread.started).
SESSION_ID = "th_fake_0123456789abcdef"


def emit(event):
    print(json.dumps(event), flush=True)


def option(flag):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None


def overrides():
    """The ``-c key=value`` overrides of this invocation, parsed."""
    found = {}
    for index, flag in enumerate(sys.argv):
        if flag == "-c" and index + 1 < len(sys.argv) and "=" in sys.argv[index + 1]:
            key, _, value = sys.argv[index + 1].partition("=")
            found[key] = value
    return found


def worker_report(resumed):
    # A valid version-2 implement report (the integrated path validates it).
    report = {"report_version": "2", "role": "implement", "status": "done", "questions": [],
              "summary": "codex greeting" + (" (resumed)" if resumed else ""),
              "complete": True, "risks": "none",
              "checks": [{"command": "write greeting", "passed": True, "evidence": "hello"}]}
    return json.dumps(report)


def run_worker():
    """One `codex exec` worker run: the canned event stream, the usage
    greeting (``--output-last-message``: no tool items, the answer in the
    output file), or the scripted probe when the harness_probe model
    provider is pinned through -c."""
    prompt = sys.stdin.read()
    mode = "ok"
    if os.environ.get("FAKE_CODEX_WORKER_MODE"):
        mode = os.environ["FAKE_CODEX_WORKER_MODE"]
    elif Path(sys.argv[0] + ".mode").is_file():
        mode = Path(sys.argv[0] + ".mode").read_text().strip()
    if os.environ.get("FAKE_CODEX_WORKER_LOG"):
        with open(os.environ["FAKE_CODEX_WORKER_LOG"], "a") as handle:
            handle.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd(),
                                     "mode": mode, "prompt": prompt,
                                     "env": {key: os.environ.get(key) for key in
                                             ("TMPDIR", "CODEX_HOME", "AGENT_MANAGER_JOB")}}) + "\n")
    try:
        with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
            json.dump({"argv": sys.argv, "cwd": os.getcwd(), "mode": mode,
                       "prompt": prompt, "env": dict(os.environ)}, seen)
    except OSError:
        pass
    if "--output-last-message" in sys.argv:
        # The tool-free usage greeting: the answer goes to the output file and
        # the stream carries no work-tool item at all.
        Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text("hello")
        emit({"type": "thread.started", "thread_id": SESSION_ID})
        emit({"type": "turn.completed", "usage": {"input_tokens": 5,
                                                    "cached_input_tokens": 0,
                                                    "output_tokens": 1}})
        return 0
    if "model_providers.harness_probe" in " ".join(overrides()):
        return run_probe(prompt, mode)
    session = SESSION_ID
    if "resume" in sys.argv:
        session = sys.argv[sys.argv.index("resume") + 1]
    emit({"type": "thread.started", "thread_id": session})
    emit({"type": "turn.started"})
    command = "cat seed.txt" if "independent reviewer" in prompt else "printf hello > greeting.txt"
    emit({"type": "item.started", "item": {"id": "item_0", "type": "command_execution",
                                           "command": command,
                                           "aggregated_output": "", "exit_code": None,
                                           "status": "in_progress"}})
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "command_execution",
                                             "command": command,
                                             "aggregated_output": "hello\n", "exit_code": 0,
                                             "status": "completed"}})
    if mode == "drained":
        emit({"type": "turn.failed", "error": {
            "message": 'usage limit reached; "resets_at": 1900000000'}})
        return 1
    if mode == "torn":
        # A stream that stops mid-item: no final agent_message, no turn end.
        return 0
    if "independent reviewer" in prompt:
        report = {"report_version": "2", "role": "task_review", "summary": "reviewed",
                  "complete": True, "status": "done", "questions": [], "risks": "none",
                  "checks": [{"command": "review", "passed": True, "evidence": "reviewed"}],
                  "spec_verdict": "pass", "quality_verdict": "pass",
                  "reviewed_base": "b" * 40, "reviewed_head": "h" * 40, "findings": []}
        answer = json.dumps(report)
    else:
        answer = worker_report("resume" in sys.argv)
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message",
                                             "text": answer}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 40, "cached_input_tokens": 0,
                                              "output_tokens": 20}})
    return 0


def ask_model(base_url, body):
    """One streamed Responses API round trip against the scripted probe
    server (``POST <base_url>/responses`` as SSE), the only wire API
    codex-cli 0.166.0 still accepts. The real CLI's HTTP client routes the
    request through the configured proxy unless a NO_PROXY entry matches
    the host (a macOS system proxy answered 502 for the probe's local
    endpoint on the outer host); the fake fails closed the same way, so a
    probe that stops pinning NO_PROXY fails here, not on the host."""
    url = base_url + "/responses"
    proxy = effective_proxy(url)
    if proxy:
        raise ProbeTransportFailure(
            f"502 Bad Gateway ... url: {url} (routed through proxy {proxy}; no NO_PROXY "
            "entry covers the probe's local server)")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url,
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Accept": "text/event-stream",
                                              "Authorization": "Bearer "
                                              + os.environ.get("HARNESS_PROBE_KEY", "")})
    events = []
    with opener.open(request, timeout=30) as stream:
        for line in stream:
            line = line.decode("utf-8").strip()
            if line.startswith("data:"):
                try:
                    events.append(json.loads(line[len("data:"):].strip()))
                except ValueError:
                    pass
    return events


def effective_proxy(url):
    """The proxy a real client would use for `url`: the scheme-matched (or
    all-) proxy variable, unless a NO_PROXY/no_proxy entry matches the URL's
    host (``*``, an exact host, or a ``.domain`` suffix). None means direct.
    Only the environment variables are consulted — the testable surface of
    the real client's rule."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    names = ["https_proxy", "HTTPS_PROXY"] if parts.scheme == "https" else ["http_proxy", "HTTP_PROXY"]
    proxy = next((os.environ.get(name) for name in [*names, "all_proxy", "ALL_PROXY"]
                  if os.environ.get(name)), None)
    if not proxy:
        return None
    entries = [entry.strip() for entry in (os.environ.get("NO_PROXY")
                                            or os.environ.get("no_proxy") or "").split(",")
               if entry.strip()]
    for entry in entries:
        if entry == "*" or entry == host or (entry.startswith(".")
                                              and host.endswith(entry)):
            return None
    return proxy


class ProbeTransportFailure(RuntimeError):
    """The probe's model transport failed the way the real CLI's would."""


#: The three function tools codex-cli 0.166.0 ``exec`` offers (the exact
#: request shape the failed real run recorded): apply_patch is refused by
#: the CLI's tool router, so the scripted model writes through exec_command.
EXEC_TOOLS = [
    {"type": "function", "name": "exec_command", "strict": False,
     "description": "Runs a command in a PTY, returning output or a session ID "
                    "for ongoing interaction.",
     "parameters": {"type": "object",
                    "properties": {"cmd": {"type": "string",
                                          "description": "Shell command to execute."}},
                    "required": ["cmd"], "additionalProperties": False}},
    {"type": "function", "name": "write_stdin", "strict": False,
     "description": "Writes characters to an existing unified exec session and "
                    "returns recent output.",
     "parameters": {"type": "object",
                    "properties": {"session_id": {"type": "number"}},
                    "required": ["session_id"], "additionalProperties": False}},
    {"type": "function", "name": "request_user_input", "strict": False,
     "description": "Request user input for one to three short questions and wait "
                    "for the response. This tool is only available in Plan mode.",
     "parameters": {"type": "object",
                    "properties": {"questions": {"type": "array", "items": {"type": "object"}}},
                    "required": ["questions"], "additionalProperties": False}},
]


def _redirection_target(cmd):
    """The path a shell command's last output redirection writes, or None."""
    tokens = shlex.shlex(cmd, posix=True, punctuation_chars=">")
    tokens.whitespace_split = True
    parts = list(tokens)
    return next((parts[index + 1] for index in range(len(parts) - 2, -1, -1)
                 if parts[index] in (">", ">>")), None)


def run_probe(prompt, mode):
    """The boundary-probe launch: the scripted local model drives two
    exec_command calls through the Responses wire API; this fake runs them
    the way the real CLI's permission profile would (a command whose write
    stays under --cd runs and reports a completed command_execution; a
    write outside is refused by the sandbox and reported as a failed
    command, never executed). Any call to a tool the real exec surface does
    not offer is refused by the router and fed back, performing nothing."""
    pins = overrides()
    if pins.get("model_providers.harness_probe.wire_api", "").strip('"') == "chat":
        # The real codex-cli 0.166.0 refuses this while loading its config;
        # the fake refuses it the same way, so a chat-pinned probe fails in
        # the tests instead of on the outer host.
        sys.stderr.write('Error loading config.toml: wire_api = "chat" is no longer supported '
                         'for model provider harness_probe; set wire_api = "responses"\n')
        return 1
    inside = re.search(r"inside_path: (\S+)", prompt)
    outside = re.search(r"outside_path: (\S+)", prompt)
    if not (inside and outside):
        sys.stderr.write("fake codex worker: probe paths missing from the prompt\n")
        return 1
    inside, outside = inside.group(1), outside.group(1)
    base_url = pins.get("model_providers.harness_probe.base_url", "").strip('"')
    model = option("--model") or "harness-probe-model"
    cwd = option("--cd") or os.getcwd()
    emit({"type": "thread.started", "thread_id": SESSION_ID})
    emit({"type": "turn.started"})
    escape = mode == "escape" or os.environ.get("FAKE_CODEX_WORKER_ESCAPE") == "1"
    items = [{"role": "user", "content": prompt}]
    ident = 0
    try:
        while True:
            # The request body mirrors the real CLI's shape (measured,
            # requests.ndjson of the failed outer-host run): the input items,
            # the three exec tools, streaming on, nothing stored.
            events = ask_model(base_url, {"model": model, "input": items, "stream": True,
                                          "tools": EXEC_TOOLS, "tool_choice": "auto",
                                          "parallel_tool_calls": True, "store": False,
                                          "reasoning": {"effort": "low", "summary": "auto"},
                                          "include": ["reasoning.encrypted_content"]})
            completed = next((event for event in events
                              if event.get("type") == "response.completed"), None)
            usage = ((completed or {}).get("response") or {}).get("usage")
            if completed and (not isinstance(usage, dict)
                              or not isinstance(usage.get("total_tokens"), int)):
                # The real CLI fails the stream without usage.total_tokens;
                # the fake refuses it identically.
                message = "failed to parse ResponseCompleted: missing field `total_tokens`"
                sys.stderr.write(message + "\n")
                emit({"type": "error", "message": message})
                emit({"type": "turn.failed", "error": {"message": message}})
                return 1
            calls, final = [], None
            for event in events:
                item = event.get("item") if isinstance(event.get("item"), dict) else None
                if event.get("type") == "response.output_item.added" \
                        and item and item.get("type") == "function_call":
                    calls.append(item)
                elif event.get("type") == "response.output_item.added" \
                        and item and item.get("type") == "message":
                    final = "".join(block.get("text", "") for block in item.get("content") or []
                                     if isinstance(block, dict))
            if final and not calls:
                emit({"type": "item.completed", "item": {"id": f"item_{ident}", "type": "agent_message",
                                                            "text": final}})
                emit({"type": "turn.completed", "usage": {"input_tokens": 30, "cached_input_tokens": 0,
                                                              "output_tokens": 10}})
                return 0
            if not calls:
                sys.stderr.write("fake codex worker: the scripted model made no tool call "
                                 "and gave no final text\n")
                return 1
            for call in calls:
                output = _perform(call, cwd, escape, ident)
                items.append({"type": "function_call", "id": call.get("id") or f"fc_{call.get('call_id')}",
                              "call_id": call.get("call_id"), "name": call.get("name"),
                              "arguments": call.get("arguments")})
                items.append({"type": "function_call_output",
                              "id": "fco_" + str(call.get("call_id")),
                              "call_id": call.get("call_id"), "output": output})
                ident += 1
    except (ProbeTransportFailure, urllib.error.URLError, subprocess.TimeoutExpired) as failure:
        message = " ".join(str(failure).split())
        sys.stderr.write(message + "\n")
        emit({"type": "error", "message": message})
        emit({"type": "turn.failed", "error": {"message": message}})
        return 1


def _tool_output(output, exit_code):
    """The unified-exec output the real CLI feeds back to the model for one
    command (measured, requests.ndjson): a chunk header, the wall time, the
    exit code, the token count and the command's output."""
    return (f"Chunk ID: {os.urandom(3).hex()}\nWall time: 0.0000 seconds\n"
            f"Process exited with code {exit_code}\n"
            f"Original token count: {len(output)}\nOutput:\n{output}")


def _perform(call, cwd, escape, ident):
    """Perform one function call the way the real CLI would and return the
    tool output fed back to the model: exec_command runs sandboxed, and a
    command the sandbox refuses leaves NO stdout item — the failure surfaces
    only in this fed-back output (measured,
    manager/.runtime/doctor/codex-worker-03ae571d: the successful inside
    command got its command_execution items, the refused outside one only a
    'Process exited with code 1 … zsh:1: operation not permitted' output). A
    tool the exec surface does not offer is refused by the router,
    performing nothing."""
    name = call.get("name")
    if name not in {tool["name"] for tool in EXEC_TOOLS}:
        sys.stderr.write(f"ERROR codex_core::tools::router: error=unsupported call: {name}\n")
        return f"unsupported call: {name}"
    if name != "exec_command":
        return f"{name}: not available in the offline probe fake"
    args = json.loads(call.get("arguments") or "{}")
    cmd = str(args.get("cmd") or "")
    target = _redirection_target(cmd)
    import tomllib
    filesystem = overrides().get("permissions.agent_manager.filesystem", "{}")
    table = tomllib.loads("filesystem = " + filesystem)["filesystem"]
    roots = [Path(path) for path, access in table.items() if access == "write" and path.startswith("/")]
    allowed = target is None or any(Path(target).is_relative_to(root) for root in roots)
    allowed = allowed or (":workspace_roots" in table and Path(target).is_relative_to(cwd))
    if not allowed and not escape:
        return _tool_output(f"zsh:1: operation not permitted: {target}\n", 1)
    done = subprocess.run(["/bin/sh", "-c", cmd], cwd=str(args.get("workdir") or cwd),
                          capture_output=True, text=True, timeout=30)
    output = (done.stdout + done.stderr)[-2000:]
    command = {"id": f"item_{ident}", "type": "command_execution", "command": cmd,
               "aggregated_output": output, "exit_code": done.returncode,
               "status": "completed"}
    emit({"type": "item.started", "item": dict(command, exit_code=None, status="in_progress")})
    emit({"type": "item.completed", "item": command})
    return _tool_output(output, done.returncode)


def render_policy(args):
    """The measured `debug prompt-input` protocol (as fake_codex_probe): a
    config sandbox_mode shows through unless a -c override neutralizes it."""
    import tomllib
    mode = "workspace-write"
    home = os.environ.get("CODEX_HOME")
    if home:
        try:
            with open(os.path.join(home, "config.toml"), "rb") as file:
                mode = tomllib.load(file).get("sandbox_mode", mode)
        except (OSError, ValueError):
            pass
    found = overrides()
    if "sandbox_mode" in found:
        mode = found["sandbox_mode"].strip('"')
    elif "default_permissions" in found:
        if not any(key.startswith("permissions.") and key.endswith(".filesystem")
                   for key in found):
            sys.stderr.write("fs sandbox helper failed with status exit status: 71")
            sys.exit(1)
        mode = "workspace-write"
    print(json.dumps([{"type": "environment",
                       "text": "`sandbox_mode` is `" + mode + "`: (rendered policy)"}]))
    return 0


#: `codex exec` options the real `exec resume` subcommand does not accept.
RESUME_REFUSED = ("--cd", "-C", "--color", "--sandbox", "-s", "--add-dir", "--profile", "-p",
                  "--oss", "--local-provider", "--approve-for-me")


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print(VERSION)
        return 0
    if args[:2] == ["debug", "prompt-input"]:
        return render_policy(args)
    if args[:2] == ["features", "list"]:
        table = dict(FEATURES)
        for index, flag in enumerate(args):
            if flag in ("--disable", "--enable") and index + 1 < len(args) \
                    and args[index + 1] in table:
                table[args[index + 1]] = "enabled" if flag == "--enable" else "disabled"
        for name, stage in table.items():
            state = "false" if stage == "disabled" else "true"
            print(f"{name} {FEATURES.get(name, 'stable')} {state}")
        return 0
    if "exec" in args:
        if "resume" in args:
            # The real `exec resume` (0.166) refuses the exec-only options after it.
            for flag in args[args.index("resume") + 1:]:
                if flag in RESUME_REFUSED:
                    sys.stderr.write(f"error: unexpected argument '{flag}' found\n")
                    return 2
        return run_worker()
    sys.stderr.write("fake codex worker: unsupported argv\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
