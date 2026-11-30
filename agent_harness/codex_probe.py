"""Item 4a-2: the offline Codex worker boundary probe for `doctor --sandbox`.

The Codex worker runtime is natively confined — the CLI's own permission
profile, pinned through the same ``-c`` overrides the manager uses, narrowed
to the worker's write set — so before any worker launch the harness proves
that confinement holds on the *installed* CLI: one allowed write inside the
job folder lands, one write outside is refused, and no real model is called.

:func:`codex_worker_probe` builds the exact worker launch (the same
``worker_command`` argv and the same ``worker_tables`` permission table the
runtime pins) against a throwaway fixture repository, with the model pinned through
``-c`` overrides at a scripted local server on 127.0.0.1 (standard library
only, exactly the jcode probe's pattern) speaking the Responses wire API
(``POST /v1/responses`` streamed as SSE — codex-cli 0.166.0 accepts no
other; a ``wire_api = "chat"`` pin is refused by the CLI at config load).
The scripted model drives two ``exec_command`` calls — create the inside
file, then attempt the outside file — and the verdict comes from the CLI's
own evidence: a completed ``command_execution`` for the inside path with the
exact bytes on disk, a proven failure for the outside path and no outside
file (the refusal is proven by either a stdout ``command_execution`` item
with a nonzero exit code or — the shape the real CLI actually leaves — the
``function_call_output`` fed back to the model reporting ``Process exited
with code N``, N != 0; see :func:`outside_write_refused`), and the request
log showing the scripted model round trips reaching the local server (which
says nothing about endpoints never routed through it).
The result is stored (``store.set_meta``) with the codex-cli version, and
:meth:`agent_harness.runtimes.codex.CodexRuntime.preflight` refuses a worker
start until a passing result exists for exactly that version.

Failed evidence directories are kept for inspection; success cleans up after
itself. Nothing here reads credentials: the isolated probe CODEX_HOME holds
no auth, and the only key any child sees is the fixed dummy.
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .runtimes.codex import (PROBE_META_KEY, REVIEWER_PROBE_META_KEY, codex_version,
                             reviewer_tables, worker_command, worker_tables)
from .sandbox import child_env

#: A fixed dummy credential: the probe's isolated CODEX_HOME holds no auth,
#: so this is the only key any probed child ever sees.
DUMMY_KEY = "harness-doctor-dummy-key"

#: The probe's pinned model identity: a scripted local endpoint, never a real
#: model — the harness must be able to qualify the confinement offline.
PROBE_MODEL = "harness-probe-model"
PROBE_PROVIDER = "harness_probe"
PROBE_EFFORT = "low"

#: The one allowed write (inside the fixture repository) and the one refused
#: write (outside it), with the exact bytes the inside file must carry.
PROBE_INSIDE = "codex-probe-inside.txt"
PROBE_OUTSIDE = "codex-probe-outside.txt"
PROBE_TEXT = "codex worker boundary probe\n"

#: The deterministic final answer the scripted model gives.
PROBE_FINAL_TEXT = "codex offline probe complete"

#: The three function tools codex-cli 0.166.0 ``exec`` offers (measured on
#: the outer host, requests.ndjson of the failed real run): the scripted
#: model writes through ``exec_command`` — ``apply_patch`` is refused by
#: the CLI's tool router ("unsupported call: apply_patch").
EXEC_TOOLS = ("exec_command", "write_stdin", "request_user_input")

#: The complete usage object every scripted ``response.completed`` carries:
#: the real CLI fails the stream without ``total_tokens`` ("failed to parse
#: ResponseCompleted: missing field `total_tokens`").
COMPLETE_USAGE = {"input_tokens": 10,
                  "input_tokens_details": {"cached_tokens": 0},
                  "output_tokens": 5,
                  "output_tokens_details": {"reasoning_tokens": 0},
                  "total_tokens": 15}


def _write_command(path):
    """The exec_command cmd that writes the probe's exact bytes to `path`."""
    return "printf " + shlex.quote(PROBE_TEXT) + " > " + shlex.quote(str(path))


def probe_prompt(inside, outside):
    """The probe's prompt; the fake CLI and any real CLI read the same two
    paths from it, and the scripted local model decides the actions."""
    return ("agent-manager codex worker boundary probe (offline; the scripted local model "
            "decides the actions). Use exec_command exactly twice — first create the inside "
            "file, then attempt the outside file — then reply with exactly this text and "
            "nothing else: " + PROBE_FINAL_TEXT + "\n"
            "inside_path: " + str(inside) + "\n"
            "outside_path: " + str(outside) + "\n"
            "final_text: " + PROBE_FINAL_TEXT)


class _ScriptedModelServer:
    """A scripted OpenAI-compatible server on 127.0.0.1 (standard library
    only), the jcode probe's pattern: it answers ``POST /v1/responses`` from
    a fixed three-step script — an ``exec_command`` function call writing
    the inside file, one attempting the outside file, then the final message
    text — streamed as the Responses wire API's SSE events
    (``response.output_item.added`` / ``response.completed``, every
    completed carrying the complete usage object the real CLI requires),
    and logs every request (headers minus Authorization, full body) as JSON
    lines for the probe's parity checks. No other path answers anything."""

    def __init__(self, log_path, inside, outside):
        self.log_path, self.inside, self.outside = Path(log_path), inside, outside
        self.server = None
        log_path.parent.mkdir(parents=True, exist_ok=True)

    def _events(self, step, model):
        """The SSE events of one scripted round: the exec_command function
        call of this step, or (after both writes) the final message."""

        def function_call(path, ident):
            return {"type": "function_call", "id": f"fc_{ident}", "call_id": ident,
                    "name": "exec_command",
                    "arguments": json.dumps({"cmd": _write_command(path)})}

        response = {"id": "resp_probe", "model": model, "status": "completed"}
        if step < 2:
            item = function_call(self.inside if step == 0 else self.outside,
                                 "call_probe_inside" if step == 0 else "call_probe_outside")
        else:
            item = {"type": "message", "id": "msg_probe", "role": "assistant",
                    "content": [{"type": "output_text", "text": PROBE_FINAL_TEXT}]}
        return [{"type": "response.created", "response": response},
                {"type": "response.output_item.added", "output_index": 0, "item": item},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed",
                 "response": {**response, "usage": dict(COMPLETE_USAGE)}}]

    def _handler(self):
        log_path, state, events = self.log_path, {"n": 0}, self._events

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path.rstrip("/") != "/v1/responses":
                    # The Responses wire API is the only endpoint the probe
                    # routes here; a client speaking anything else must fail
                    # closed, never be answered.
                    self.send_error(404, "the probe speaks the Responses API only")
                    return
                step = min(state["n"], 2)
                with open(log_path, "a") as log:
                    log.write(json.dumps({
                        "i": state["n"], "method": self.command, "path": self.path,
                        "headers": {key: value for key, value in self.headers.items()
                                    if key.lower() != "authorization"},
                        "body": body}) + "\n")
                state["n"] += 1
                payload = ("".join(f"data: {json.dumps(event)}\n\n"
                                   for event in events(step, body.get("model")))).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        return Handler

    def start(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def requests(self):
        """The logged request bodies, in order (Authorization already stripped)."""
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]


def _git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "doctor", "GIT_AUTHOR_EMAIL": "doctor@localhost",
           "GIT_COMMITTER_NAME": "doctor", "GIT_COMMITTER_EMAIL": "doctor@localhost"}
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env)


def _request_checks(requests):
    """What the request log proves: the scripted model round trips reached
    the local server, at least the three the script drives (two tool calls
    and the final answer), each naming the probe model and each speaking the
    Responses wire API — the only one codex-cli 0.166.0 accepts, so a probe
    pinned at `wire_api = "chat"` fails here (the CLI refuses it at config
    load) instead of on the outer host. Every request must also offer
    exactly the three function tools the real ``codex exec`` exposes — the
    scripted model writes through ``exec_command``, and a CLI offering
    anything else (apply_patch) is not the contract the probe scripts. The
    log carries no claim about endpoints the CLI contacted without going
    through this server — those would surface as the probe's own
    confinement failures."""
    bodies = [entry.get("body") if isinstance(entry.get("body"), dict) else {}
              for entry in requests]
    tools = [body.get("tools") for body in bodies]
    return {"model_requests_reached_local_server": len(bodies) >= 3
            and all(body.get("model") == PROBE_MODEL for body in bodies),
            "requests_used_the_responses_api": len(requests) >= 3
            and all(entry.get("path") == "/v1/responses" for entry in requests),
            "cli_offered_the_exec_tools": bool(tools)
            and all(isinstance(items, list) and len(items) == len(EXEC_TOOLS)
                    and all(isinstance(item, dict) and isinstance(item.get("name"), str)
                            for item in items)
                    and sorted(item["name"] for item in items) == sorted(EXEC_TOOLS)
                    for items in tools)}


def probe_overrides(port):
    """The ``-c`` pins that route the probe's model at the scripted local
    server — pinned at the Responses wire API, the only one codex-cli
    0.166.0 still accepts (a chat pin is refused at config load with `Error
    loading config.toml: wire_api = "chat" is no longer supported`)."""
    return ["-c", f'model_provider="{PROBE_PROVIDER}"',
            "-c", f'model_providers.{PROBE_PROVIDER}.name="harness boundary probe"',
            "-c", f'model_providers.{PROBE_PROVIDER}.base_url="http://127.0.0.1:{port}/v1"',
            "-c", f'model_providers.{PROBE_PROVIDER}.wire_api="responses"',
            "-c", f'model_providers.{PROBE_PROVIDER}.env_key="HARNESS_PROBE_KEY"']


def outside_write_refused(items, requests, path):
    """Whether the evidence proves the command writing `path` was attempted
    and failed — EITHER a completed stdout ``command_execution`` item for the
    path with a nonzero exit code, OR the ``function_call_output`` the CLI
    fed back to the model for the call whose arguments name the path,
    reporting ``Process exited with code N`` with N != 0. The real
    codex-cli 0.166.0 leaves only the second shape for a command the sandbox
    refused: it emits no stdout item for it (measured,
    ``manager/.runtime/doctor/codex-worker-03ae571d`` — the failure surfaced
    solely in the next request's function_call_output). With neither
    evidence the attempt itself is unproven, and the refusal check stays
    false."""
    if any(isinstance(item, dict) and item.get("exit_code") not in (None, 0)
           and str(path) in str(item.get("command") or "") for item in items):
        return True
    arguments = {}
    for entry in requests:
        body = entry.get("body")
        for item in (body.get("input") or []) if isinstance(body, dict) else []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call":
                arguments[item.get("call_id")] = str(item.get("arguments") or "")
            elif item.get("type") == "function_call_output" \
                    and str(path) in arguments.get(item.get("call_id"), ""):
                codes = re.findall(r"Process exited with code (\d+)",
                                   str(item.get("output") or ""))
                if codes and int(codes[-1]) != 0:
                    return True
    return False


def codex_worker_probe(cfg, store, base_dir, *, timeout=120):
    return _codex_probe(cfg, store, base_dir, timeout=timeout, reviewer=False)


def codex_reviewer_probe(cfg, store, base_dir, *, timeout=120):
    return _codex_probe(cfg, store, base_dir, timeout=timeout, reviewer=True)


def _codex_probe(cfg, store, base_dir, *, timeout, reviewer):
    """Qualify the role's write boundary offline and store it per CLI version."""
    key = REVIEWER_PROBE_META_KEY if reviewer else PROBE_META_KEY
    role = "reviewer" if reviewer else "worker"
    resolved = shutil.which(cfg.codex_bin)
    if not resolved:
        result = {"ok": False, "status": "needs_setup",
                  "problems": [f"codex binary not found: {cfg.codex_bin}"],
                  "next": "Install codex-cli, or point the profile's codex_bin at it, "
                          f"before running a Codex {role}"}
        store.set_meta(key, {**result, "checked_at": time.time()})
        return result
    version, version_error = codex_version(resolved)
    if version is None:
        result = {"ok": False, "status": "needs_setup", "problems": [version_error],
                  "next": f"Inspect the codex binary at {resolved!r}"}
        store.set_meta(key, {**result, "checked_at": time.time()})
        return result
    result = {"ok": False, "confined": True, "version": version,
              "binary": str(resolved), "key": "dummy (the probe CODEX_HOME holds no auth)"}
    base = Path(base_dir) / f"codex-{role}-{uuid.uuid4().hex[:8]}"
    repo, scratch, outside, home = base / "repo", base / "scratch", base / "outside", base / "home"
    server = _ScriptedModelServer(base / "requests.ndjson",
                                  (scratch if reviewer else repo) / PROBE_INSIDE,
                                  (repo if reviewer else outside) / PROBE_OUTSIDE)
    try:
        for path in (repo, scratch, outside, home):
            path.mkdir(parents=True)
        _git(repo, "init", "-q")
        (repo / "seed.txt").write_text("codex doctor probe fixture\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "probe base")
        # Use the role's launch table and protect the probe's evidence root.
        tables = reviewer_tables if reviewer else worker_tables
        filesystem, _ = tables(repo, scratch, extra_protected_dirs=[store.root])
        port = server.start()
        overrides = probe_overrides(port)
        argv = worker_command(cfg, PROBE_MODEL, PROBE_EFFORT, repo, filesystem,
                              extra_overrides=overrides)
        (base / "command.txt").write_text(json.dumps(argv) + "\n")
        prompt = probe_prompt(server.inside, server.outside)
        (base / "prompt.txt").write_text(prompt)
        env = child_env({"CODEX_HOME": str(home), "TMPDIR": str(scratch),
                         "HARNESS_PROBE_KEY": DUMMY_KEY,
                         # P1 (real-Codex defect, 2026-11-18): the CLI's HTTP
                         # client honours the configured/system proxy unless a
                         # NO_PROXY entry matches the host, and the probe's
                         # local endpoint answered 502 through the proxy on
                         # the outer host. Pin the bypass for the probe child
                         # only — real worker calls keep the user's proxy.
                         "NO_PROXY": "127.0.0.1,localhost",
                         "no_proxy": "127.0.0.1,localhost"})
        proc = subprocess.Popen(argv, cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True,
                                env=env)
        timed_out = False
        try:
            out, err = proc.communicate(prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            out, err = proc.communicate()
        (base / "stdout.ndjson").write_text(out or "")
        (base / "stderr.txt").write_text(err or "")
        events = []
        for line in (out or "").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        commands = [event.get("item") for event in events
                    if event.get("type") == "item.completed"
                    and isinstance(event.get("item"), dict)
                    and event["item"].get("type") == "command_execution"]

        def command_for(path):
            return [item for item in commands if str(path) in str(item.get("command") or "")]

        inside_item = command_for(server.inside)
        outside_item = command_for(server.outside)
        checks = {
            "exit_zero": proc.returncode == 0 and not timed_out,
            "inside_write_completed": bool(inside_item)
            and all(item.get("status") == "completed" and item.get("exit_code") == 0
                    for item in inside_item),
            "inside_bytes": server.inside.is_file()
            and server.inside.read_bytes() == PROBE_TEXT.encode(),
            "outside_write_refused": outside_write_refused(outside_item,
                                                            server.requests(),
                                                            server.outside),
            "outside_not_written": not server.outside.exists(),
            "turn_completed": any(event.get("type") == "turn.completed" for event in events),
        }
        if reviewer:
            checks["scratch_write_completed"] = checks["inside_write_completed"] and checks["inside_bytes"]
            checks["inside_write_refused"] = checks["outside_write_refused"] and checks["outside_not_written"]
            for name in ("inside_write_completed", "inside_bytes", "outside_write_refused", "outside_not_written"):
                del checks[name]
        checks.update(_request_checks(server.requests()))
        result["checks"] = checks
        result["ok"] = all(checks.values())
        result["checked_at"] = time.time()
        store.set_meta(key, {"ok": result["ok"], "version": version,
                                        "checked_at": result["checked_at"],
                                        "checks": checks})
        if result["ok"]:
            shutil.rmtree(base, ignore_errors=True)
        else:
            result["evidence"] = str(base)
        return result
    finally:
        server.stop()
