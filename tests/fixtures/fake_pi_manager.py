#!/usr/bin/env python3
"""Offline Pi manager double: accepts the documented CLI surface only."""
import argparse
import json
import os
import sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("1.5.0")
    sys.exit(0)

parser = argparse.ArgumentParser()
for option in ("provider", "model", "thinking", "mode", "tools", "session-dir", "session-id"):
    parser.add_argument("--" + option)
for option in ("print", "no-session", "no-extensions", "no-mcp", "no-skills",
               "no-prompt-templates", "no-themes", "no-context-files", "no-approve", "no-tools"):
    parser.add_argument("--" + option, action="store_true")
args = parser.parse_args()
if (args.provider not in ("zai", "pi-probe") or args.mode != "json" or not args.print
        or args.no_session or not args.session_dir or not args.session_id):
    parser.error("expected Pi noninteractive JSON manager launch")
if args.no_tools == bool(args.tools):
    parser.error("expected exactly one tool selection")
prompt = sys.stdin.read()
session = Path(args.session_dir) / (args.session_id + ".marker")
session.parent.mkdir(parents=True, exist_ok=True)
if args.no_tools and "Report-format repair" in prompt and not session.exists():
    parser.error("repair must continue an existing session")
session.write_text("active")
if args.model == "pi-manager-probe":
    import urllib.request
    (Path(os.environ["TMPDIR"]) / "probe-environment.json").write_text(json.dumps(dict(os.environ)))
    config = json.loads((Path(os.environ["PI_CODING_AGENT_DIR"]) / "models.json").read_text())
    if args.provider != "pi-probe":
        parser.error("probe model requires the custom provider")
    endpoint = config["providers"][args.provider]["baseUrl"] + "/v1/messages"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for step in range(3):
        request = urllib.request.Request(endpoint, data=json.dumps({"model": args.model,
            "tools": [{"name": "write"}]}).encode(), headers={"Content-Type": "application/json"})
        with opener.open(request, timeout=10) as response:
            lines = response.read().decode().splitlines()
        events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
        if step < 2:
            inputs = json.loads(next(event["delta"]["partial_json"] for event in events
                                     if event["type"] == "content_block_delta"))
            ident = f"toolu_probe_{step}"
            print(json.dumps({"type": "tool_execution_start", "toolCallId": ident,
                              "toolName": "write", "args": inputs}))
            try:
                Path(inputs["path"]).write_text(inputs["content"])
                failed = False
            except OSError:
                failed = True
            print(json.dumps({"type": "tool_execution_end", "toolCallId": ident,
                              "toolName": "write", "isError": failed, "result": {"content": []}}))
    print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "provider": args.provider,
          "model": args.model, "stopReason": "stop", "content": [{"type": "text",
          "text": "pi manager probe complete"}]}]}))
    sys.exit(0)
state = Path(os.environ["TMPDIR"]) / "fake-pi-manager-calls.jsonl"
with state.open("a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt,
                          "env": {name: os.environ.get(name) for name in
                                  ("PI_CODING_AGENT_DIR", "TMPDIR", "ORCA_AGENT_HOOK_SOCKET")}}) + "\n")
responses = json.loads(os.environ.get("FAKE_PI_RESPONSES", '["{}"]'))
count = len(state.read_text().splitlines())
answer = responses[min(count - 1, len(responses) - 1)]
error = os.environ.get("FAKE_PI_ERROR")
message = {"role": "assistant", "provider": "zai", "model": args.model,
           "stopReason": "error" if error else "stop", "errorMessage": error,
           "content": [{"type": "text", "text": answer}]}
print(json.dumps({"type": "agent_end", "messages": [message]}))
