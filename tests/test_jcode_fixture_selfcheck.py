"""Offline self-check for the jcode fake-server fixture (B1).

Exercises tests/fixtures/jcode_fake_openai.py in-process against 127.0.0.1:
scripted text and tool-call replies (streaming and not), request logging with
Authorization stripped, the 429 step, and the mid-stream abort. No jcode
binary, no network beyond localhost, nothing outside .test-tmp.
"""
import json
import socket
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import jcode_fake_openai as fake


# Never route localhost through the system proxy (it is on, on this machine).
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(port, body, headers=None):
    req = urllib.request.Request(
        "http://127.0.0.1:%d/v1/chat/completions" % port,
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", **(headers or {})})
    return OPENER.open(req, timeout=10)


class FakeServerSelfCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=".test-tmp")
        self.log = str(Path(self.tmp.name) / "requests.ndjson")
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self.tmp.cleanup()

    def start(self, script, port=0):
        server, actual = fake.serve(port, self.log, script)
        self.servers.append(server)
        return actual

    def logged(self):
        with open(self.log) as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_text_reply_and_logging(self):
        port = self.start([{"text": "hello"}])
        with post(port, {"model": "glm-5.3-flash", "stream": False,
                         "reasoning_effort": "max", "thinking": {"type": "enabled"},
                         "tools": [{"type": "function",
                                    "function": {"name": "read"}}],
                         "messages": [{"role": "user", "content": "hi"}]},
                        headers={"Authorization": "Bearer secret"}) as resp:
            data = json.load(resp)
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")
        self.assertEqual(data["choices"][0]["message"]["content"], "hello")
        events = self.logged()
        self.assertEqual(len(events), 1)
        body = events[0]["body"]
        self.assertEqual(body["model"], "glm-5.3-flash")
        self.assertEqual(body["reasoning_effort"], "max")
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual([t["function"]["name"] for t in body["tools"]], ["read"])
        self.assertNotIn("authorization", {k.lower() for k in events[0]["headers"]})

    def test_streaming_tool_call(self):
        port = self.start([{"tool": "bash", "args": {"command": "ls"}}])
        with post(port, {"model": "m", "stream": True, "messages": []}) as resp:
            raw = resp.read().decode()
        self.assertIn('"finish_reason":"tool_calls"', raw.replace(" ", ""))
        self.assertIn("data: [DONE]", raw)
        body = self.logged()[0]["body"]
        self.assertEqual(body["messages"], [])

    def test_error_step(self):
        port = self.start([{"status": 429, "body": {"error": {"code": "1310"}}}])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            post(port, {"model": "m", "messages": []})
        self.assertEqual(ctx.exception.code, 429)
        self.assertIn(b"1310", ctx.exception.read())

    def test_abort_ends_stream_without_done(self):
        port = self.start([{"text": "partial", "abort": True}])
        with post(port, {"model": "m", "stream": True, "messages": []}) as resp:
            raw = resp.read()
        self.assertIn(b'"partial"', raw)
        # a torn stream: the client sees the chunk, but never a [DONE] marker
        self.assertNotIn(b"[DONE]", raw)
        self.assertEqual(len(self.logged()), 1)

if __name__ == "__main__":
    unittest.main()
