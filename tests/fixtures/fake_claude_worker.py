#!/usr/bin/env python3
"""A scripted fake Claude Code CLI for the Claude *worker/reviewer* runtime
tests (item 8c-1).

It enforces the real CLI's launch contract instead of accepting anything:

- ``--version`` answers the version line the harness's version reader parses;
- ``-p``/``--print`` with ``--output-format stream-json`` is refused without
  ``--verbose`` exactly like the real CLI, which requires the pair;
- unknown flags are refused (the real CLI's commander error), and the flags
  that take values validate them (``--settings`` and ``--mcp-config`` must be
  JSON, ``--tools`` a list of known built-in tool names, ``--output-format``
  and ``--permission-mode`` from their enums);
- a worker launch answers the measured stream-json contract one run uses:
  the ``system`` init event carrying the session id a ``--resume`` needs,
  ``assistant`` tool_use and ``user`` tool_result message events, the final
  ``result`` event with the answer text and token usage, and the
  ``rate_limit_event`` shape a drained account reports.

A ``mode`` file beside the binary (or ``FAKE_CLAUDE_WORKER_MODE``) selects
success, a usage-limit failure or a torn stream; every worker invocation
records its argv, cwd, environment and prompt under ``$TMPDIR/seen.json`` and
appends to ``$FAKE_CLAUDE_WORKER_LOG``.

For the offline boundary probe (``doctor --sandbox --runtime claude``) the
launch carries ``ANTHROPIC_BASE_URL`` at a scripted local server; the fake
then performs the model round trips itself against that endpoint (the
Anthropic Messages API streamed as SSE) and performs the scripted ``Write``
tool calls the way the real CLI would under the harness's Seatbelt profile:
the write goes through the operating system, so a path the profile refuses
fails with the OS error and is reported back to the model as an errored
tool_result — the fake never decides the boundary itself. The fake's HTTP
client honours the configured proxy variables unless a NO_PROXY entry matches
the host (the macOS system proxy answered 502 for the probe's local endpoint
on the outer host, item 4b's P1), failing closed exactly like the real
client.

It is test infrastructure, never a model endpoint: every byte of "model"
output is synthetic and localhost-only.
"""
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

#: The version line the harness's claude version reader parses.
VERSION = "2.1.318 (Claude Code)"

#: The one session id the fake worker reports (its system/init event).
SESSION_ID = "sess-claude-fake-0123456789abcdef"

#: The built-in tool names the installed CLI accepts in ``--tools`` (the
#: manager's verified set plus the LS/listing tool the worker maps `ls` to).
KNOWN_TOOLS = ("Read", "Write", "Edit", "MultiEdit", "Glob", "Grep", "LS", "Bash",
               "Task", "WebFetch", "WebSearch", "TodoRead", "TodoWrite", "NotebookEdit")

#: Boolean flags (no value); every other known flag takes exactly one.
BOOL_FLAGS = ("--print", "-p", "--verbose", "--restricted", "--strict-mcp-config",
              "--no-session-persistence", "--version", "--help")
#: The value flags this fake accepts; anything else is an unknown option.
VALUE_FLAGS = ("--model", "--effort", "--output-format", "--resume", "--continue",
               "--tools", "--settings", "--mcp-config", "--permission-mode",
               "--permission-prompts", "--add-dir", "--json-schema", "--system-prompt",
               "--append-system-prompt", "--cwd")
OUTPUT_FORMATS = ("text", "json", "stream-json")
PERMISSION_MODES = ("default", "acceptEdits", "bypassPermissions", "plan")


def emit(event):
    print(json.dumps(event), flush=True)


def option(flag, default=None):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


class UsageError(Exception):
    """The CLI refused the argv, exactly like the real commander front end."""


def parse_args(argv):
    """Strict argv parsing: known flags only, one value each, values
    validated where the real CLI validates them."""
    found, add_dirs, tools, settings, mcp_config = {}, [], None, None, None
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag in BOOL_FLAGS:
            found[flag] = True
            index += 1
            continue
        if flag not in VALUE_FLAGS:
            raise UsageError(f"unknown option '{flag}'")
        if index + 1 >= len(argv):
            raise UsageError(f"option '{flag}' requires a value")
        value = argv[index + 1]
        if flag == "--add-dir":
            add_dirs.append(value)
        elif flag == "--tools":
            tools = value
        elif flag == "--settings":
            settings = value
        elif flag == "--mcp-config":
            mcp_config = value
        else:
            found[flag] = value
        index += 2
    for name, text, parse in (("--settings", settings, json.loads),
                              ("--mcp-config", mcp_config, json.loads)):
        if text is not None:
            try:
                document = parse(text)
            except ValueError:
                raise UsageError(f"option '{name}' value is not valid JSON") from None
            if not isinstance(document, dict):
                raise UsageError(f"option '{name}' value must be a JSON object")
    if tools is not None:
        names = [name for name in tools.split(",") if name]
        if not names or any(name not in KNOWN_TOOLS for name in names):
            raise UsageError(f"unknown tool in --tools: {tools!r}")
        found["--tools"] = names
    found["--add-dir"] = add_dirs
    return found


def worker_report(resumed):
    # A valid version-2 implement report (the integrated path validates it).
    report = {"report_version": "2", "role": "implement", "status": "done", "questions": [],
              "summary": "claude greeting" + (" (resumed)" if resumed else ""),
              "complete": True, "risks": "none",
              "checks": [{"command": "write greeting", "passed": True, "evidence": "hello"}]}
    return json.dumps(report)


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


def ask_model(base_url, body):
    """One streamed Messages API round trip against the scripted probe server
    (``POST <base_url>/v1/messages`` as SSE). The real CLI's HTTP client
    routes the request through the configured proxy unless a NO_PROXY entry
    matches the host; the fake fails closed the same way, so a probe that
    stops pinning NO_PROXY fails here, not on the host."""
    url = base_url.rstrip("/") + "/v1/messages?beta=true"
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
                                              + os.environ.get("ANTHROPIC_AUTH_TOKEN", "")})
    events = []
    with opener.open(request, timeout=30) as stream:
        for line in stream:
            line = line.decode("utf-8").strip()
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[len("data:"):].strip())
            except ValueError:
                continue
            events.append(event)
    return events


def blocks_of(events):
    """The content blocks of one scripted SSE turn: tool_use inputs (the
    input_json_delta partials joined) and text blocks (the text_delta joined),
    in index order — the shapes the real CLI reassembles."""
    blocks, partial, text = {}, {}, {}
    for event in events:
        kind = event.get("type")
        if kind == "content_block_start":
            block = dict(event.get("content_block") or {})
            if block.get("type") == "tool_use":
                partial[event.get("index")] = ""
            elif block.get("type") == "text":
                text[event.get("index")] = ""
            blocks[event.get("index")] = block
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            index = event.get("index")
            if delta.get("type") == "input_json_delta":
                partial[index] = partial.get(index, "") + delta.get("partial_json", "")
            elif delta.get("type") == "text_delta":
                text[index] = text.get(index, "") + delta.get("text", "")
    for index, block in blocks.items():
        if block.get("type") == "tool_use":
            try:
                block["input"] = json.loads(partial.get(index) or "{}")
            except ValueError:
                block["input"] = {}
        elif block.get("type") == "text":
            block["text"] = text.get(index, "")
    return [blocks[index] for index in sorted(blocks)]


def _write_file(path, content):
    """Perform one Write tool call the way the real CLI does: through the
    operating system, creating parent directories. The Seatbelt profile the
    harness wraps the process in decides whether the write lands — the fake
    never second-guesses it — and a refused write is reported as the OS
    error."""
    try:
        Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        Path(path).expanduser().write_text(content, encoding="utf-8")
        return None
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"


def run_probe(prompt, parsed):
    """The boundary-probe launch: the scripted local model drives Write and Bash
    tool calls through the Messages API; this fake performs them through the
    OS (the harness's Seatbelt profile refuses the outside one) and feeds the
    results back, ending with the scripted final text."""
    inside = re.search(r"inside_path: (\S+)", prompt)
    outside = re.search(r"outside_path: (\S+)", prompt)
    final = re.search(r"final_text: (.+)", prompt)
    if not (inside and outside and final):
        sys.stderr.write("fake claude worker: probe paths missing from the prompt\n")
        return 1
    inside, outside, final_text = inside.group(1), outside.group(1), final.group(1).strip()
    base_url = os.environ.get("ANTHROPIC_BASE_URL", "")
    model = option("--model") or "harness-probe-model"
    cwd = os.getcwd()
    emit({"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": model,
          "cwd": cwd, "tools": parsed.get("--tools") or [], "mcp_servers": []})
    tools = [{"name": name, "description": f"the {name} tool",
              "input_schema": {"type": "object"}}
             for name in (parsed.get("--tools") or ["Write"])]
    messages = [{"role": "user", "content": prompt}]
    try:
        if not effective_proxy(base_url):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            request = urllib.request.Request(base_url.rstrip("/") + "/api/hello", method="HEAD")
            with opener.open(request, timeout=30) as response:
                response.read()
        ask_model(base_url, {"model": model, "max_tokens": 1024,
                             "messages": messages, "stream": True})
        while True:
            events = ask_model(base_url, {"model": model, "max_tokens": 1024,
                                          "messages": messages, "tools": tools,
                                          "stream": True})
            calls = [block for block in blocks_of(events)
                     if block.get("type") == "tool_use"]
            texts = [block.get("text", "") for block in blocks_of(events)
                     if block.get("type") == "text"]
            if not calls:
                answer = "".join(texts).strip()
                if not answer:
                    sys.stderr.write("fake claude worker: the scripted model made no tool "
                                     "call and gave no final text\n")
                    return 1
                emit({"type": "result", "subtype": "success", "is_error": False,
                      "result": answer, "session_id": SESSION_ID,
                      "usage": {"input_tokens": 30, "output_tokens": 10}})
                return 0
            content = [{"type": "tool_use", "id": call.get("id"), "name": call.get("name"),
                        "input": call.get("input") or {}} for call in calls]
            emit({"type": "assistant", "message": {"id": "msg_probe", "role": "assistant",
                                                   "model": model, "content": content},
                  "session_id": SESSION_ID})
            results = []
            for call in calls:
                arguments = call.get("input") or {}
                if call.get("name") == "Bash" and "Bash" in (parsed.get("--tools") or []):
                    try:
                        tmp = Path(os.environ.get("CLAUDE_CODE_TMPDIR") or f"/tmp/claude-{os.getuid()}")
                        (tmp / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / SESSION_ID).mkdir(parents=True, exist_ok=True)
                        done = subprocess.run(arguments.get("command", ""), shell=True,
                                              capture_output=True, text=True, timeout=30)
                        error = done.stderr or f"exit {done.returncode}" if done.returncode else None
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        error = f"{type(exc).__name__}: {exc}"
                elif call.get("name") != "Write":
                    error = f"unsupported tool in the offline probe: {call.get('name')}"
                else:
                    error = _write_file(arguments.get("file_path"),
                                        str(arguments.get("content") or ""))
                results.append({"type": "tool_result", "tool_use_id": call.get("id"),
                                "content": error or "Write confirmed",
                                "is_error": error is not None})
            emit({"type": "user", "message": {"role": "user", "content": results},
                  "session_id": SESSION_ID})
            messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user", "content": results})
    except ProbeTransportFailure as failure:
        message = " ".join(str(failure).split())
        sys.stderr.write(message + "\n")
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": message, "session_id": SESSION_ID,
              "usage": {"input_tokens": 1, "output_tokens": 1}})
        return 1


def run_worker(parsed):
    """One `-p` worker run: the canned stream-json contract, or the scripted
    probe when ANTHROPIC_BASE_URL pins the local scripted model endpoint."""
    prompt = sys.stdin.read()
    mode = "ok"
    if os.environ.get("FAKE_CLAUDE_WORKER_MODE"):
        mode = os.environ["FAKE_CLAUDE_WORKER_MODE"]
    elif Path(sys.argv[0] + ".mode").is_file():
        mode = Path(sys.argv[0] + ".mode").read_text().strip()
    if os.environ.get("FAKE_CLAUDE_WORKER_LOG"):
        with open(os.environ["FAKE_CLAUDE_WORKER_LOG"], "a") as handle:
            handle.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd(),
                                     "mode": mode, "prompt": prompt,
                                     "env": {key: os.environ.get(key) for key in
                                             ("TMPDIR", "CLAUDE_CONFIG_DIR",
                                              "AGENT_MANAGER_JOB", "ANTHROPIC_BASE_URL")}}) + "\n")
    try:
        with open(os.path.join(os.environ["TMPDIR"], "seen.json"), "w") as seen:
            json.dump({"argv": sys.argv, "cwd": os.getcwd(), "mode": mode,
                       "prompt": prompt, "env": dict(os.environ)}, seen)
    except OSError:
        pass
    output_format = parsed.get("--output-format") or "text"
    if output_format not in OUTPUT_FORMATS:
        raise UsageError(f"unknown --output-format {output_format!r}")
    streaming = output_format == "stream-json"
    if streaming and "--verbose" not in parsed:
        # The real CLI refuses the pair: stream-json without --verbose.
        sys.stderr.write("Error: --verbose is required with --output-format stream-json "
                         "in --print mode\n")
        return 1
    if parsed.get("--permission-mode") and parsed["--permission-mode"] not in PERMISSION_MODES:
        raise UsageError(f"unknown --permission-mode {parsed['--permission-mode']!r}")
    if os.environ.get("ANTHROPIC_BASE_URL"):
        return run_probe(prompt, parsed)
    session = parsed.get("--resume") or SESSION_ID
    model = parsed.get("--model") or "claude-sonnet-5"
    report = worker_report(parsed.get("--resume") is not None)
    plain = [("system", {"subtype": "init", "session_id": session, "model": model,
                         "cwd": os.getcwd(),
                         "tools": parsed.get("--tools") or [], "mcp_servers": []}),
             ("assistant", {"id": "msg_1", "role": "assistant", "model": model,
                            "content": [{"type": "tool_use", "id": "toolu_1", "name": "Write",
                                         "input": {"file_path": "greeting.txt",
                                                   "content": "hello\n"}}]}),
             ("user", {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "toolu_1",
                  "content": "Write confirmed", "is_error": False}]})]
    if mode == "drained":
        # The account window the manager path already recognises: a rejected
        # rate_limit_event (with the reset) and an error result.
        reset = 1900000001
        emit({"type": "rate_limit_event",
              "rate_limit_info": {"status": "rejected", "resetsAt": reset}})
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "You've hit your usage limit. Your limit will reset at "
                        "2030-05-17T09:46:41Z.",
              "session_id": session, "usage": {"input_tokens": 10, "output_tokens": 2}})
        return 1
    if mode == "torn":
        # A stream that stops before the result event, exit code zero.
        for kind, message in plain:
            emit({"type": kind, "message": message, "session_id": session})
        return 0
    if not streaming:
        # text/json modes print only the answer (the stream events above are
        # the stream-json contract; the harness always launches stream-json).
        print(report)
        return 0
    for kind, message in plain:
        emit({"type": kind, "message": message, "session_id": session})
    emit({"type": "result", "subtype": "success", "is_error": False,
          "result": report, "session_id": session,
          "usage": {"input_tokens": 40, "cache_read_input_tokens": 0, "output_tokens": 20}})
    return 0


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print(VERSION)
        return 0
    try:
        parsed = parse_args(args)
    except UsageError as error:
        sys.stderr.write(f"error: {error}\n")
        return 2
    if "--version" in parsed:
        print(VERSION)
        return 0
    if not ("--print" in parsed or "-p" in parsed):
        sys.stderr.write("error: this fake serves -p/--print launches only\n")
        return 2
    try:
        return run_worker(parsed)
    except UsageError as error:
        # A bad enum value surfaces inside the worker run, after argv
        # parsing: answer like the real commander front end, never a
        # traceback.
        sys.stderr.write(f"error: {error}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
