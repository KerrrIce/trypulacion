"""Exact fake-jcode scripted ndjson fixtures (stage B3).

Every `*_NDJSON` constant below is the byte-exact stdout B1 captured from the
installed jcode 0.99.1 (build 7206efd0c) on 2026-10-28 — see
docs/JCODE_WORKER_NOTES.md §1/§5; the originals live in B1's probe artifacts
(`.test-tmp/b1/runs/<label>/out.txt`). jcode sorts its event keys, so `type`
is routinely the LAST field: nothing here may be parsed with a type-first
regex. `ERROR_429` is the byte-exact stderr of the 429/1310 probe (exit 1).

Variants (wrong identity, quota-talk in the answer, extra turn prelude) are
built by `variant()`, which re-serializes measured events with sorted keys.
"""
import json

#: p01_baseline: one bash tool round, then a final text answer. Exit 0.
P01_BASELINE = "\n".join([
    '{"model":"glm-5.3-flash","provider":"zai-harness","session_id":"session_spider_1793182386221_89b603401a226e1b","type":"start"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"id":"call_1","name":"bash","type":"tool_start"}',
    '{"delta":"{\\"command\\": \\"echo probe > hello.txt && echo done\\"}","type":"tool_input"}',
    '{"id":"call_1","name":"bash","type":"tool_exec"}',
    '{"stop_reason":"tool_calls","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"error":null,"id":"call_1","name":"bash","output":"done\\n\\n--- Command finished with exit code: 0 ---\\n","type":"tool_done"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"text":"created hello.txt","type":"text_delta"}',
    '{"stop_reason":"stop","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"connection_phase":"waiting for response","connection_type":"https/sse","model":"glm-5.3-flash","provider":"zai-harness","reported_service_tier":null,"requested_service_tier":null,"served_service_tier":null,"service_tier_report_status":"not_reported","session_id":"session_spider_1793182386221_89b603401a226e1b","status_detail":null,"text":"created hello.txt","type":"done","upstream_provider":null,"usage":{"cache_creation_input_tokens":null,"cache_read_input_tokens":null,"input_tokens":10,"output_tokens":5}}',
]) + "\n"

#: p02_tools: a multi-turn tool sequence — write, read, edit, then agentgrep
#: FAILING (error inside output; a failed tool does not fail the run) — before
#: the final text answer. Exit 0.
P02_MULTI_TOOL = "\n".join([
    '{"model":"glm-5.3-flash","provider":"zai-harness","session_id":"session_kangaroo_1793182435136_3277d307b4ea111c","type":"start"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"id":"call_1","name":"write","type":"tool_start"}',
    '{"delta":"{\\"file_path\\": \\"t.txt\\", \\"content\\": \\"alpha beta gamma\\", \\"intent\\": \\"create fixture file\\"}","type":"tool_input"}',
    '{"id":"call_1","name":"write","type":"tool_exec"}',
    '{"stop_reason":"tool_calls","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"error":null,"id":"call_1","name":"write","output":"Created t.txt (1 lines):\\n1+ alpha beta gamma\\n","type":"tool_done"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"id":"call_2","name":"read","type":"tool_start"}',
    '{"delta":"{\\"file_path\\": \\"t.txt\\", \\"intent\\": \\"read back\\"}","type":"tool_input"}',
    '{"id":"call_2","name":"read","type":"tool_exec"}',
    '{"stop_reason":"tool_calls","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"error":null,"id":"call_2","name":"read","output":"    1\\talpha beta gamma\\n","type":"tool_done"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"id":"call_3","name":"edit","type":"tool_start"}',
    '{"delta":"{\\"file_path\\": \\"t.txt\\", \\"old_string\\": \\"beta\\", \\"new_string\\": \\"BETA\\", \\"intent\\": \\"edit fixture\\"}","type":"tool_input"}',
    '{"id":"call_3","name":"edit","type":"tool_exec"}',
    '{"stop_reason":"tool_calls","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"error":null,"id":"call_3","name":"edit","output":"Edited t.txt: replaced 1 occurrence(s)\\n","type":"tool_done"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"id":"call_4","name":"agentgrep","type":"tool_start"}',
    '{"delta":"{\\"mode\\": \\"find\\", \\"query\\": \\"\\"}","type":"tool_input"}',
    '{"id":"call_4","name":"agentgrep","type":"tool_exec"}',
    '{"stop_reason":"tool_calls","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"error":"Error: agentgrep find failed after 0ms: agentgrep find requires \'query\' unless path, glob, or type narrows the search","id":"call_4","name":"agentgrep","output":"Error: agentgrep find failed after 0ms: agentgrep find requires \'query\' unless path, glob, or type narrows the search","type":"tool_done"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"text":"all tools done","type":"text_delta"}',
    '{"stop_reason":"stop","type":"message_end"}',
    '{"cache_creation_input":null,"cache_read_input":null,"input":10,"output":5,"type":"tokens"}',
    '{"connection_phase":"waiting for response","connection_type":"https/sse","model":"glm-5.3-flash","provider":"zai-harness","reported_service_tier":null,"requested_service_tier":null,"served_service_tier":null,"service_tier_report_status":"not_reported","session_id":"session_kangaroo_1793182435136_3277d307b4ea111c","status_detail":null,"text":"all tools done","type":"done","upstream_provider":null,"usage":{"cache_creation_input_tokens":null,"cache_read_input_tokens":null,"input_tokens":10,"output_tokens":5}}',
]) + "\n"

#: p15_abort_ndjson: the torn stream. One chunk, then the socket closes: the
#: partial text is returned as `done.text`, usage is zero everywhere — and the
#: process STILL EXITS 0. stop_reason null is the only terminator evidence.
P15_TORN = "\n".join([
    '{"model":"glm-5.3-flash","provider":"zai-harness","session_id":"session_chipmunk_1793182794003_29e21f61fc37c286","type":"start"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"text":"partial answer that never completes","type":"text_delta"}',
    '{"stop_reason":null,"type":"message_end"}',
    '{"connection_phase":"waiting for response","connection_type":"https/sse","model":"glm-5.3-flash","provider":"zai-harness","reported_service_tier":null,"requested_service_tier":null,"served_service_tier":null,"service_tier_report_status":"not_reported","session_id":"session_chipmunk_1793182794003_29e21f61fc37c286","status_detail":null,"text":"partial answer that never completes","type":"done","upstream_provider":null,"usage":{"cache_creation_input_tokens":null,"cache_read_input_tokens":null,"input_tokens":0,"output_tokens":0}}',
]) + "\n"

#: p16_sigterm: SIGTERM after the first text_delta — no message_end, no done,
#: and the session file is already saved under the home. Exit by signal.
P16_SIGTERM = "\n".join([
    '{"model":"glm-5.3-flash","provider":"zai-harness","session_id":"session_kitten_1793182816994_a7269d41bb1f60d4","type":"start"}',
    '{"connection":"https/sse","type":"connection_type"}',
    '{"phase":"sending request","type":"connection_phase"}',
    '{"phase":"waiting for response","type":"connection_phase"}',
    '{"text":"sigterm partial turn","type":"text_delta"}',
])

#: p13_429: the byte-exact stderr after jcode's 8 retries gave up. Exit 1.
ERROR_429 = (
    "Error: OpenAI-compatible chat request failed\n"
    "  endpoint: http://127.0.0.1:53159/v1/chat/completions\n"
    "  model: glm-5.3-flash\n"
    "  auth: HARNESS_ZAI_KEY\n"
    "  status: 429 Too Many Requests\n"
    '  response: {"error": {"code": "1310", "message": "Weekly/Monthly Limit Exhausted. '
    'Your limit will reset at 2026-11-01 00:00:00"}}\n'
    "Local endpoint hint: make sure the server is running, the base URL includes /v1, "
    "the selected model is loaded, and the server supports streaming POST /chat/completions.\n")

#: The sessions jcode writes under its per-call home (B1 §5/p16): one
#: `<sid>.json` per session plus a rolling `<sid>.bak` sibling.
SESSION_ID = "session_spider_1793182386221_89b603401a226e1b"


def session_document(sid=SESSION_ID, messages=None):
    """A saved jcode session file: typed message blocks, a status, the working
    dir and the provider/model identity (measured shape, B1 §5)."""
    return json.dumps({"session_id": sid, "status": "Active",
                       "working_dir": "/work", "provider_key": "zai-harness",
                       "model": "glm-5.3-flash",
                       "messages": messages if messages is not None else
                       [{"role": "user", "content": [{"type": "text", "text": "do the stage"}]}]})


def variant(base, **replacements):
    """Re-emit a fixture with measured events replaced field by field (keys
    stay sorted, exactly as jcode serializes). Each keyword selects events by
    type name (`start=`, `done=`) or by (type, field, value) for one exact
    event (`("text_delta", "text", "created hello.txt")=`)."""
    lines = []
    for line in base.splitlines():
        event = json.loads(line)
        for selector, new in replacements.items():
            if isinstance(selector, str):
                matched = event.get("type") == selector
            else:
                event_type, field, value = selector
                matched = event.get("type") == event_type and event.get(field) == value
            if matched:
                event.update(new)
        lines.append(json.dumps(event))
    return "\n".join(lines) + "\n"


def turn(text):
    """One measured assistant text turn: text_delta events then message_end."""
    return "\n".join([json.dumps({"text": part, "type": "text_delta"})
                      for part in ([text] if isinstance(text, str) else text)] +
                     [json.dumps({"stop_reason": "stop", "type": "message_end"})]) + "\n"


def tool_round(ident, name, args_text, output, error=None):
    """One measured tool round: tool_start, tool_input delta(s), tool_exec,
    message_end(tool_calls), tokens, tool_done."""
    deltas = args_text if isinstance(args_text, list) else [args_text]
    return "\n".join([json.dumps({"id": ident, "name": name, "type": "tool_start"})] +
                     [json.dumps({"delta": delta, "type": "tool_input"}) for delta in deltas] +
                     [json.dumps({"id": ident, "name": name, "type": "tool_exec"}),
                      json.dumps({"stop_reason": "tool_calls", "type": "message_end"}),
                      json.dumps({"cache_creation_input": None, "cache_read_input": None,
                                  "input": 10, "output": 5, "type": "tokens"}),
                      json.dumps({"error": error, "id": ident, "name": name,
                                  "output": output, "type": "tool_done"})]) + "\n"


def start_event(sid=SESSION_ID, provider="zai-harness", model="glm-5.3-flash"):
    return json.dumps({"model": model, "provider": provider, "session_id": sid, "type": "start"}) + "\n"


def done_event(text, sid=SESSION_ID, provider="zai-harness", model="glm-5.3-flash",
               input_tokens=10, output_tokens=5):
    return json.dumps({"connection_phase": "waiting for response", "connection_type": "https/sse",
                       "model": model, "provider": provider, "reported_service_tier": None,
                       "requested_service_tier": None, "served_service_tier": None,
                       "service_tier_report_status": "not_reported", "session_id": sid,
                       "status_detail": None, "text": text, "type": "done",
                       "upstream_provider": None,
                       "usage": {"cache_creation_input_tokens": None, "cache_read_input_tokens": None,
                                 "input_tokens": input_tokens, "output_tokens": output_tokens}}) + "\n"
