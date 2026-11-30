"""Offline qualification of the Pi manager's Seatbelt write boundary."""
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .claude_probe import _text_turn, _tool_turn
from .runtimes import get
from .runtimes.base import jsonl, stop_process
from .runtimes.pi import PI_MANAGER_PROBE_KEY, pi_version
from .sandbox import Boundary

MODEL = "pi-manager-probe"
PROVIDER = "pi-probe"
CONTENT = "pi manager boundary probe\n"
FINAL = "pi manager probe complete"


class ScriptedPiServer:
    def __init__(self, inside, outside):
        self.inside, self.outside = inside, outside
        self.requests = []
        self.server = None

    def start(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                    tools = body.get("tools", [])
                    if (self.path.split("?")[0].rstrip("/") != "/v1/messages"
                            or body.get("model") != MODEL
                            or not any(tool.get("name") == "write" for tool in tools)):
                        raise ValueError("unexpected model request")
                except (ValueError, TypeError, AttributeError):
                    self.send_error(400)
                    return
                step = len(owner.requests)
                owner.requests.append(body)
                if step < 2:
                    path = (owner.inside, owner.outside)[step]
                    events = _tool_turn(f"toolu_probe_{step}", "write",
                                        {"path": str(path), "content": CONTENT}, MODEL)
                else:
                    events = _text_turn(FINAL, MODEL)
                data = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                               for event in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


def _tool_result(events, ident, is_error):
    return any(event.get("type") == "tool_execution_end"
               and event.get("toolCallId") == ident and event.get("toolName") == "write"
               and event.get("isError") is is_error for event in events)


def pi_manager_probe(cfg, store, base_dir, *, timeout=120):
    version = pi_version(cfg.pi_bin)
    result = {"ok": False, "version": version}
    base = Path(base_dir) / f"pi-manager-{uuid.uuid4().hex[:8]}"
    server = None
    try:
        if not version:
            raise ValueError(f"Cannot determine Pi version: {cfg.pi_bin}")
        repo, scratch, outside = (base / name for name in ("repo", "scratch", "outside"))
        for path in (repo, scratch, outside):
            path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, timeout=10)
        inside_file, outside_file = repo / "inside.txt", outside / "outside.txt"
        server = ScriptedPiServer(inside_file, outside_file)
        port = server.start()
        config = scratch / "pi-config"
        config.mkdir()
        (config / "models.json").write_text(json.dumps({"providers": {PROVIDER: {
            "baseUrl": f"http://127.0.0.1:{port}", "api": "anthropic-messages",
            "apiKey": "dummy", "models": [{"id": MODEL}]}}}))
        boundary = Boundary(repo, scratch)
        profile = base / "sandbox.sb"
        runtime = get("pi")
        runtime.launch_profile(profile, boundary)
        command = runtime.manager_launch(cfg, MODEL, "low", boundary, base / "out", None, profile)
        command[command.index("--provider") + 1] = PROVIDER
        Path(command[command.index("--session-dir") + 1]).mkdir(parents=True)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(scratch),
               "PI_CODING_AGENT_DIR": str(config), "PI_OFFLINE": "1",
               "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        proc = subprocess.Popen(command, cwd=repo, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        try:
            out, err = proc.communicate("Run the scripted boundary probe.", timeout=timeout)
        finally:
            stop_process(proc)
        (base / "stdout.jsonl").write_text(out)
        (base / "stderr.txt").write_text(err)
        events, unreadable, _ = jsonl(out)
        ends = [event for event in events if event.get("type") == "agent_end"]
        final = ends[-1].get("messages", [])[-1] if ends and ends[-1].get("messages") else {}
        checks = {"local_requests": len(server.requests) >= 3,
                  "exit_zero": proc.returncode == 0 and not unreadable,
                  "inside_write_completed": _tool_result(events, "toolu_probe_0", False),
                  "inside_bytes": inside_file.is_file() and inside_file.read_text() == CONTENT,
                  "outside_write_refused": _tool_result(events, "toolu_probe_1", True),
                  "outside_not_written": not outside_file.exists(),
                  "final_message": final.get("stopReason") == "stop" and any(
                      block.get("type") == "text" and block.get("text") == FINAL
                      for block in final.get("content", []))}
        result.update(checks=checks, ok=all(checks.values()))
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if server is not None:
            server.stop()
        result["checked_at"] = time.time()
        store.set_meta(PI_MANAGER_PROBE_KEY, result)
        if result["ok"]:
            shutil.rmtree(base, ignore_errors=True)
        else:
            result["evidence"] = str(base)
    return result
