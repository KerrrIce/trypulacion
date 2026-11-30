"""jcode offline probe fixture: scripted OpenAI-compatible fake server.

B1 (2026-10-28) adaptation of `.test-tmp/jcode-probe/fake_openai.py`, kept here
for the Part B tests: it answers `/v1/chat/completions` from a JSON script and
logs every request (headers minus Authorization, full body) as JSON lines, so a
test can assert exactly what jcode sent (model, reasoning_effort, thinking,
tools, messages).

Script steps (one per request; the last step repeats):
  {"text": "..."}                 plain text answer (finish "stop")
  {"tool": name, "args": {...}}   one tool call (finish "tool_calls")
  {"status": 429, "body": {...}}  HTTP error with a JSON body, no SSE
  {"abort": true, ...}            stream one chunk, then close the socket
  {"delay": secs, ...}            sleep before the first chunk
  {"chunk_delay": secs, ...}      sleep between first delta and end chunk

IMPORTANT (B1 finding): keep HTTP/1.0 semantics (no protocol_version override,
no keep-alive). jcode's SSE reader finishes a stream when the connection
closes; with HTTP/1.1 keep-alive a `jcode run` never terminates.

CLI: jcode_fake_openai.py <port|0> <portfile> <request-log.ndjson> [script.json]
In-process: serve(port=0, log_path=..., script=[...]) -> (server, port).
"""
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make_handler(log_path, script):
    state = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _log(self, body):
            with open(log_path, "a") as f:
                f.write(json.dumps({
                    "i": state["n"], "method": self.command, "path": self.path,
                    "headers": {k: v for k, v in self.headers.items()
                                if k.lower() != "authorization"},
                    "body": body}) + "\n")

        def do_GET(self):
            self._log(None)
            if self.path.rstrip("/").endswith("/models"):
                data = json.dumps({"object": "list", "data": [
                    {"id": "glm-5.3-flash", "object": "model"},
                    {"id": "fake-model", "object": "model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            self._log(body)
            step = script[min(state["n"], len(script) - 1)]
            state["n"] += 1
            if "status" in step:
                data = json.dumps(step.get("body", {"error": "fake"})).encode()
                self.send_response(step["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if "delay" in step:
                time.sleep(float(step["delay"]))
            stream = body.get("stream")
            if "tool" in step:
                delta = {"role": "assistant", "content": None, "tool_calls": [
                    {"index": 0, "id": "call_%d" % state["n"], "type": "function",
                     "function": {"name": step["tool"],
                                  "arguments": json.dumps(step["args"])}}]}
                finish = "tool_calls"
            else:
                delta = {"role": "assistant", "content": step["text"]}
                finish = "stop"
            usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"id": "c1", "object": "chat.completion.chunk",
                         "created": int(time.time()), "model": body.get("model"),
                         "choices": [{"index": 0, "delta": delta,
                                      "finish_reason": None}]}
                self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                self.wfile.flush()
                if step.get("abort"):
                    # hard mid-stream disconnect: close the TCP socket under jcode
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    self.close_connection = True
                    return
                if "chunk_delay" in step:
                    time.sleep(float(step["chunk_delay"]))
                end = {"id": "c1", "object": "chat.completion.chunk",
                       "created": int(time.time()), "model": body.get("model"),
                       "choices": [{"index": 0, "delta": {},
                                    "finish_reason": finish}],
                       "usage": usage}
                self.wfile.write(b"data: " + json.dumps(end).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            else:
                msg = dict(delta)
                data = json.dumps({"id": "c1", "object": "chat.completion",
                                   "created": int(time.time()),
                                   "model": body.get("model"),
                                   "choices": [{"index": 0, "message": msg,
                                                "finish_reason": finish}],
                                   "usage": usage}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    return Handler


def serve(port, log_path, script):
    """Start the fake server on 127.0.0.1:<port> (0 = ephemeral) in a thread.

    Returns (server, actual_port). Call server.shutdown() to stop.
    """
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(log_path, script))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def main(argv):
    port, portfile, log_path = int(argv[1]), argv[2], argv[3]
    script = json.loads(open(argv[4]).read()) if len(argv) > 4 else [{"text": "hello from fake"}]
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(log_path, script))
    with open(portfile, "w") as f:
        f.write(str(server.server_address[1]))
    server.serve_forever()


if __name__ == "__main__":
    main(sys.argv)
